"""Support functions for LLM gateway streaming and provider selection."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Callable, Optional, Protocol, cast

from ..contracts.gateway import (
    GatewayContext,
    GatewayLayer,
    LLMGatewayRequest,
    LLMGatewayRoute,
    ProviderHealthPort,
    TenantQuotaPort,
)
from ..core.tokens import estimate_text_tokens
from ..core.messages import Message
from ..llm.base import (
    EvidenceChannel,
    LLMEvent,
    LLMProvider,
    PreparedLLMRequest,
    TextDelta,
    ThinkingDelta,
    ToolCallArgumentsDelta,
    ToolCallReady,
    ToolCallStartedDelta,
    ToolSpec,
    supports_keyword_argument,
)


RequestPolicy = Callable[[LLMGatewayRequest], tuple[bool, str]]


class PreparedProvider(Protocol):
    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
    ) -> PreparedLLMRequest: ...

    def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]: ...


def estimate_input_tokens(
    messages: Sequence[Message],
    tools: Optional[Sequence[ToolSpec]],
) -> int:
    text_chars = sum(
        estimate_text_tokens(str(getattr(message, "content", "") or ""))
        for message in messages
    )
    return text_chars + estimate_text_tokens(
        json.dumps(
            list(tools or ()),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
    )


def estimated_output_tokens(context: GatewayContext) -> int:
    for key in ("max_output_tokens", "max_tokens", "output_tokens"):
        value = context.metadata.get(key)
        if value is not None:
            try:
                return max(0, int(str(value)))
            except (TypeError, ValueError):
                continue
    return 0


def fallback_names(
    config: object,
    provider_name: str,
) -> tuple[str, ...]:
    if isinstance(config, Mapping):
        values = config.get(provider_name, ())
        if isinstance(values, str):
            return (values,)
        return tuple(str(item) for item in values)
    if isinstance(config, str):
        return (config,)
    return tuple(str(item) for item in (
        config if isinstance(config, Sequence) else ()
    ))


def prepare_provider(
    provider: LLMProvider,
    messages: Sequence[Message],
    tools: Optional[Sequence[ToolSpec]],
    evidence: Optional[EvidenceChannel],
) -> PreparedLLMRequest:
    prepare = getattr(provider, "prepare_request", None)
    if not callable(prepare):
        raise ValueError(
            "provider 不支持 prepare_request: "
            f"{getattr(provider, 'name', '?')}")
    prepared_provider = cast(PreparedProvider, provider)
    if supports_keyword_argument(
        prepared_provider.prepare_request, "evidence"
    ):
        return prepared_provider.prepare_request(
            messages,
            tools,
            evidence=evidence,
        )
    return prepared_provider.prepare_request(messages, tools)


def eligible_candidates(
    route: LLMGatewayRoute,
    request: LLMGatewayRequest,
    *,
    providers: Mapping[str, LLMProvider],
    health: ProviderHealthPort | None,
) -> tuple[str, ...]:
    output: list[str] = []
    estimated_tokens = (
        request.estimated_input_tokens + request.estimated_output_tokens)
    for name in (route.provider_name, *route.fallback_providers):
        provider = providers.get(name)
        if provider is None:
            continue
        if health is not None and not health.is_available(name):
            continue
        model = (
            request.model
            if request.provider
            else str(getattr(provider, "model", request.model))
        )
        required_tags = string_values(
            request.context.metadata.get(
                "required_provider_capabilities"))
        region = str(
            request.context.metadata.get("provider_region") or "")
        supports = getattr(provider.capabilities, "supports_request", None)
        if callable(supports):
            if not supports(
                model=model,
                estimated_tokens=estimated_tokens,
                required_tags=required_tags,
                region=region,
            ):
                continue
        elif (
            required_tags
            and not set(required_tags).issubset(
                string_values(getattr(
                    provider.capabilities, "capability_tags", ()))
            )
        ):
            continue
        output.append(name)
    return tuple(dict.fromkeys(output))


async def with_idle_timeout(
    events: AsyncIterator[LLMEvent],
    idle_timeout_seconds: float,
) -> AsyncIterator[LLMEvent]:
    iterator = events.__aiter__()
    try:
        while True:
            try:
                if idle_timeout_seconds > 0:
                    event = await asyncio.wait_for(
                        iterator.__anext__(),
                        timeout=idle_timeout_seconds,
                    )
                else:
                    event = await iterator.__anext__()
            except StopAsyncIteration:
                return
            yield event
    finally:
        close = getattr(iterator, "aclose", None)
        if callable(close):
            await close()


def is_first_token(event: LLMEvent) -> bool:
    return (
        isinstance(event, TextDelta)
        and bool(event.text)
    ) or (
        isinstance(event, ThinkingDelta)
        and bool(event.text)
    ) or isinstance(event, (
        ToolCallStartedDelta,
        ToolCallArgumentsDelta,
        ToolCallReady,
    ))


def ttft_ms(started_at: float, first_token_at: float) -> Optional[float]:
    if first_token_at <= 0:
        return None
    return max(0.0, (first_token_at - started_at) * 1000.0)


def release_quota(
    quota: TenantQuotaPort,
    tenant_id: str,
    layer: GatewayLayer,
) -> None:
    release = getattr(quota, "release", None)
    if callable(release):
        try:
            release(tenant_id, layer=layer)
        except TypeError:
            release(tenant_id)


def settle_quota(
    quota: TenantQuotaPort,
    tenant_id: str,
    reservation_id: str,
    *,
    layer: GatewayLayer = GatewayLayer.LLM,
    tokens: int | None = None,
    cost_usd: float | None = None,
    usage_known: bool = True,
) -> None:
    settle = getattr(quota, "settle", None)
    if reservation_id and callable(settle):
        try:
            settle(
                reservation_id,
                tokens=tokens,
                cost_usd=cost_usd,
                usage_known=usage_known,
            )
            return
        except KeyError:
            pass
    release_quota(quota, tenant_id, layer)


def string_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray, str)
    ):
        return tuple(str(item) for item in value if str(item))
    return ()


__all__ = [
    "PreparedProvider",
    "RequestPolicy",
    "eligible_candidates",
    "estimate_input_tokens",
    "estimated_output_tokens",
    "fallback_names",
    "is_first_token",
    "prepare_provider",
    "release_quota",
    "settle_quota",
    "string_values",
    "ttft_ms",
    "with_idle_timeout",
]
