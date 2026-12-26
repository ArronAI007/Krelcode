"""Request/attempt budgets, hard capabilities and attempt routing."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Sequence

import pytest

from krelcode.contracts.gateway_decision import (
    QuotaReservationScope,
    QuotaReservationStatus,
    TenantQuota,
)
from krelcode.contracts.gateway_request import GatewayContext, LLMGatewayRequest
from krelcode.contracts.gateway_routing import EndpointRouteDecision, ModelAlias, ModelRouteTarget
from krelcode.core.messages import ImageRef, Message
from krelcode.scheduling.gateway.health import LocalProviderHealth
from krelcode.scheduling.gateway.llm import LLMGateway, LLMGatewayDenied
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota
from krelcode.decision.llm.cache import CACHE_MODE_IMPLICIT, CacheCapabilities
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, PreparedLLMRequest, ProviderCapabilities, StreamFinished, TextDelta, ToolSpec


class AttemptProvider:
    adapter_version = "attempt-provider/7"

    def __init__(
        self,
        name: str,
        *,
        capabilities: ProviderCapabilities | None = None,
        fail_before: bool = False,
        usage: dict[str, int] | None = None,
        endpoint_id: str = "",
        model_version: str = "",
        quality_score: float = 0.0,
    ) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.model_version = model_version or f"{self.model}-v1"
        self.endpoint_id = endpoint_id
        self.quality_score = quality_score
        self.capabilities = capabilities or ProviderCapabilities(
            supports_images=True,
            supports_reasoning=True,
        )
        self.fail_before = fail_before
        self.usage = (
            {"input_tokens": 2, "output_tokens": 1}
            if usage is None else dict(usage)
        )
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        if self.fail_before:
            raise RuntimeError(f"{self.name} unavailable")
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            usage=dict(self.usage),
        )

    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> PreparedLLMRequest:
        body = f"{self.name}:{self.model}".encode()
        return PreparedLLMRequest(
            provider=self.name,
            model=self.model,
            url=f"https://{self.name}.invalid",
            headers={},
            body=body,
            request_body_tokens=2,
            payload_digest=hashlib.sha256(body).hexdigest(),
            output_limit_tokens=10,
        )

    async def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        if self.fail_before:
            raise RuntimeError(f"{self.name} unavailable")
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            usage=dict(self.usage),
        )


def _context(**metadata: object) -> GatewayContext:
    return GatewayContext(
        request_id="request-attempts",
        tenant_id="tenant-a",
        task_id="task-a",
        turn_id="turn-a",
        metadata={"max_output_tokens": 10, **metadata},
    )


async def _drain(
    gateway: LLMGateway,
    context: GatewayContext,
    messages: Sequence[Message],
) -> None:
    async for _event in gateway.stream(messages, context=context):
        pass


def test_request_and_attempt_reservations_are_settled_with_lineage() -> None:
    quota = InMemoryTenantQuota(TenantQuota(
        max_concurrent=2,
        max_requests_per_minute=10,
        max_tokens_per_minute=100,
    ))
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": AttemptProvider("primary")},
        quota=quota,
        metrics=metrics,
    )

    asyncio.run(_drain(
        gateway,
        _context(),
        [Message.user("hello")],
    ))

    stream = metrics.records[0]
    attempt = metrics.attempts[0]
    assert stream.request_reservation_id
    assert stream.attempt_ids == (attempt.attempt_id,)
    assert attempt.provider == "primary"
    assert attempt.model == "primary-model"
    assert attempt.requested_model == "primary-model"
    assert attempt.adapter_version == "attempt-provider/7"
    assert attempt.usage_source == "provider"
    assert attempt.settlement_status == "settled"
    assert attempt.attempt_reservation_id

    request = quota.reservation(stream.request_reservation_id)
    child = quota.reservation(attempt.attempt_reservation_id)
    assert request is not None
    assert child is not None
    assert request.scope is QuotaReservationScope.REQUEST
    assert child.scope is QuotaReservationScope.ATTEMPT
    assert child.parent_reservation_id == request.reservation_id
    assert request.status is QuotaReservationStatus.SETTLED
    assert child.status is QuotaReservationStatus.SETTLED
    assert request.actual_tokens == 3
    assert child.actual_tokens == 3
    assert quota.snapshot("tenant-a")["tokens_in_window"] == 3


def test_fallback_attempts_have_independent_metadata_and_usage() -> None:
    primary = AttemptProvider("primary", fail_before=True)
    fallback = AttemptProvider("fallback")
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        quota=InMemoryTenantQuota(),
        metrics=metrics,
    )

    asyncio.run(_drain(
        gateway,
        _context(),
        [Message.user("hello")],
    ))

    assert [item.provider for item in metrics.attempts] == [
        "primary",
        "fallback",
    ]
    assert [item.model for item in metrics.attempts] == [
        "primary-model",
        "fallback-model",
    ]
    assert metrics.attempts[0].outcome == "error"
    assert metrics.attempts[0].usage_source == "missing"
    assert metrics.attempts[1].outcome == "completed"
    assert metrics.attempts[1].usage_source == "provider"
    assert len(metrics.records[0].attempt_ids) == 2


def test_missing_provider_usage_is_estimated_not_claimed_as_actual() -> None:
    metrics = InMemoryGatewayMetrics()
    quota = InMemoryTenantQuota()
    gateway = LLMGateway(
        {"primary": AttemptProvider("primary", usage={})},
        metrics=metrics,
        quota=quota,
    )

    asyncio.run(_drain(
        gateway,
        _context(),
        [Message.user("hello")],
    ))

    attempt = metrics.attempts[0]
    assert attempt.usage_source == "estimated"
    assert attempt.settlement_status == "unknown_hold"
    request = quota.reservation(
        metrics.records[0].request_reservation_id)
    quota_reservation = quota.reservation(
        attempt.attempt_reservation_id)
    assert (
        request is not None
        and request.status is QuotaReservationStatus.UNKNOWN_HOLD
    )
    assert (
        quota_reservation is not None
        and quota_reservation.status is QuotaReservationStatus.UNKNOWN_HOLD
    )


def test_image_capability_is_checked_before_provider_attempt() -> None:
    cheap_without_vision = AttemptProvider(
        "cheap",
        capabilities=ProviderCapabilities(
            supports_images=False,
            cost_class="economy",
        ),
    )
    vision_fallback = AttemptProvider(
        "vision",
        capabilities=ProviderCapabilities(
            supports_images=True,
            cost_class="premium",
        ),
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {
            "cheap": cheap_without_vision,
            "vision": vision_fallback,
        },
        default_provider="cheap",
        fallback_providers=("vision",),
        metrics=metrics,
    )
    image = ImageRef(media_type="image/png", data_b64="aGVsbG8=")

    asyncio.run(_drain(
        gateway,
        _context(),
        [Message.user("describe", images=[image])],
    ))

    assert cheap_without_vision.calls == 0
    assert vision_fallback.calls == 1
    assert [item.provider for item in metrics.attempts] == ["vision"]


def test_tools_streaming_reasoning_and_cache_are_hard_capabilities() -> None:
    incapable = AttemptProvider(
        "incapable",
        capabilities=ProviderCapabilities(
            supports_tools=True,
            supports_streaming=True,
            supports_reasoning=False,
            cost_class="economy",
        ),
    )
    capable = AttemptProvider(
        "capable",
        capabilities=ProviderCapabilities(
            supports_tools=True,
            supports_streaming=True,
            supports_reasoning=True,
            cache=ProviderCapabilities().cache,
            cost_class="standard",
        ),
    )
    gateway = LLMGateway(
        {"incapable": incapable, "capable": capable},
        default_provider="incapable",
        fallback_providers=("capable",),
    )
    tools: list[ToolSpec] = [{
        "name": "read_file",
        "description": "read",
        "parameters": {"type": "object"},
    }]

    async def run() -> None:
        async for _event in gateway.stream(
            [Message.user("use a tool")],
            tools,
            context=_context(required_provider_capabilities=["reasoning"]),
        ):
            pass

    asyncio.run(run())
    assert incapable.calls == 0
    assert capable.calls == 1

    no_cache = AttemptProvider(
        "no-cache",
        capabilities=ProviderCapabilities(cost_class="economy"),
    )
    cached = AttemptProvider(
        "cached",
        capabilities=ProviderCapabilities(
            cache=CacheCapabilities(modes=(CACHE_MODE_IMPLICIT,)),
            cost_class="standard",
        ),
    )
    cache_gateway = LLMGateway(
        {"no-cache": no_cache, "cached": cached},
        default_provider="no-cache",
        fallback_providers=("cached",),
    )
    asyncio.run(_drain(
        cache_gateway,
        _context(required_provider_capabilities=["prompt_cache"]),
        [Message.user("hello")],
    ))
    assert no_cache.calls == 0
    assert cached.calls == 1

    no_stream = AttemptProvider(
        "no-stream",
        capabilities=ProviderCapabilities(supports_streaming=False),
    )
    with pytest.raises(LLMGatewayDenied, match="capability"):
        asyncio.run(_drain(
            LLMGateway({"no-stream": no_stream}),
            _context(),
            [Message.user("hello")],
        ))
    assert no_stream.calls == 0


def test_quality_passing_candidates_sort_by_cost_then_history() -> None:
    premium = AttemptProvider(
        "premium",
        capabilities=ProviderCapabilities(cost_class="premium"),
    )
    economy = AttemptProvider(
        "economy",
        capabilities=ProviderCapabilities(cost_class="economy"),
    )
    gateway = LLMGateway(
        {"premium": premium, "economy": economy},
        default_provider="premium",
        fallback_providers=("economy",),
    )
    asyncio.run(_drain(
        gateway,
        _context(),
        [Message.user("hello")],
    ))
    assert premium.calls == 0
    assert economy.calls == 1

    first = AttemptProvider("first")
    proven = AttemptProvider("proven")
    health = LocalProviderHealth(failure_threshold=10)
    health.record_failure("first", RuntimeError("degraded"))
    health.record_success("proven", latency_ms=5.0)
    history_gateway = LLMGateway(
        {"first": first, "proven": proven},
        default_provider="first",
        fallback_providers=("proven",),
        health=health,
    )
    asyncio.run(_drain(
        history_gateway,
        _context(),
        [Message.user("hello")],
    ))
    assert first.calls == 0
    assert proven.calls == 1


def test_model_alias_applies_quality_gate_before_cost_and_records_route() -> None:
    cheap = AttemptProvider(
        "cheap",
        capabilities=ProviderCapabilities(cost_class="economy"),
        endpoint_id="cheap-endpoint-1",
        model_version="cheap-2026-11",
        quality_score=0.72,
    )
    premium = AttemptProvider(
        "premium",
        capabilities=ProviderCapabilities(cost_class="premium"),
        endpoint_id="premium-endpoint-1",
        model_version="premium-2026-12",
        quality_score=0.96,
    )
    alias = ModelAlias(
        alias="coding-pro",
        version="2026.12.1",
        minimum_quality_score=0.9,
        targets=(
            ModelRouteTarget(
                provider="cheap",
                model="cheap-model",
                model_version="cheap-2026-11",
                quality_score=0.72,
            ),
            ModelRouteTarget(
                provider="premium",
                model="premium-model",
                model_version="premium-2026-12",
                quality_score=0.96,
            ),
        ),
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"cheap": cheap, "premium": premium},
        default_provider="cheap",
        model_aliases={"coding-pro": alias},
        metrics=metrics,
    )
    context = _context(model="coding-pro")

    asyncio.run(_drain(
        gateway,
        context,
        [Message.user("fix this repository")],
    ))

    assert cheap.calls == 0
    assert premium.calls == 1
    attempt = metrics.attempts[0]
    assert attempt.requested_model == "coding-pro"
    assert attempt.logical_model == "coding-pro"
    assert attempt.logical_version == "2026.12.1"
    assert attempt.model == "premium-model"
    assert attempt.model_version == "premium-2026-12"
    assert attempt.endpoint_id == "premium-endpoint-1"
    assert attempt.signal_at > 0
    assert attempt.selection_reason == "implicit_single_endpoint"
    assert attempt.signal_source == "static_model_route"
    assert attempt.model_selection_reason == (
        "static_alias_then_capability_quality_cost_history")

    route = gateway.route(LLMGatewayRequest(
        context=context,
        model="coding-pro",
        required_capabilities=("streaming",),
    ))
    assert route.model_route is not None
    assert route.model_route.alias_applied is True
    assert route.model_route.logical_version == "2026.12.1"
    assert route.model_route.quality_floor == 0.9
    assert route.model_route.selected_provider == "premium"
    assert [
        candidate.provider for candidate in route.model_route.candidates
    ] == ["premium"]
    assert route.model_route.rejected_candidates[0].provider == "cheap"
    assert route.model_route.rejected_candidates[0].reason == (
        "did_not_pass_capability_health_or_quality_gate")


def test_prepared_alias_path_preserves_model_and_endpoint_routing() -> None:
    provider = AttemptProvider(
        "prepared",
        endpoint_id="prepared-endpoint-1",
        model_version="prepared-2026-12",
    )
    alias = ModelAlias(
        alias="coding-default",
        version="2026.12.2",
        targets=(ModelRouteTarget(
            provider="prepared",
            model="prepared-model",
            model_version="prepared-2026-12",
            quality_score=0.95,
        ),),
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"prepared": provider},
        model_aliases={"coding-default": alias},
        metrics=metrics,
    )
    context = _context(model="coding-default")
    gateway.set_context(context)
    prepared = gateway.prepare_request(
        [Message.user("hello")],
        context=context,
    )

    async def run() -> None:
        async for _event in gateway.stream_prepared(prepared):
            pass

    asyncio.run(run())
    attempt = metrics.attempts[0]
    assert attempt.logical_model == "coding-default"
    assert attempt.logical_version == "2026.12.2"
    assert attempt.model == "prepared-model"
    assert attempt.endpoint_id == "prepared-endpoint-1"
    assert attempt.selection_reason == "implicit_single_endpoint"


def test_model_alias_weight_breaks_equal_cost_and_history() -> None:
    first = AttemptProvider(
        "first",
        capabilities=ProviderCapabilities(cost_class="standard"),
    )
    preferred = AttemptProvider(
        "preferred",
        capabilities=ProviderCapabilities(cost_class="standard"),
    )
    alias = ModelAlias(
        alias="coding-balanced",
        version="3",
        targets=(
            ModelRouteTarget(
                provider="first",
                model="first-model",
                quality_score=0.9,
                weight=1,
            ),
            ModelRouteTarget(
                provider="preferred",
                model="preferred-model",
                quality_score=0.9,
                weight=10,
            ),
        ),
    )
    gateway = LLMGateway(
        {"first": first, "preferred": preferred},
        model_aliases={"coding-balanced": alias},
    )

    asyncio.run(_drain(
        gateway,
        _context(model="coding-balanced"),
        [Message.user("hello")],
    ))

    assert first.calls == 0
    assert preferred.calls == 1


def test_alias_target_must_resolve_to_configured_provider_model() -> None:
    provider = AttemptProvider("provider")
    alias = ModelAlias(
        alias="coding",
        version="1",
        targets=(ModelRouteTarget(
            provider="provider",
            model="different-model",
        ),),
    )

    with pytest.raises(ValueError, match="实际模型不一致"):
        LLMGateway(
            {"provider": provider},
            model_aliases={"coding": alias},
        )


def test_endpoint_contract_is_explicitly_single_endpoint_for_now() -> None:
    decision = EndpointRouteDecision(
        logical_model="coding",
        logical_version="1",
        provider="provider",
        model="provider-model",
        endpoint_id="endpoint-1",
        selection_reason="implicit_single_endpoint",
        signal_at=12.5,
        signal_source="static_model_route",
    )

    assert decision.pooled is False
    assert decision.to_dict()["pooled"] is False
    assert decision.to_dict()["endpoint_id"] == "endpoint-1"
