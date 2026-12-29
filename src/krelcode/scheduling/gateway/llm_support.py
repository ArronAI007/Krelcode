"""Support functions for LLM gateway streaming and provider selection."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace
from typing import Callable, Optional, Protocol, cast

from krelcode.contracts.gateway_routing import ModelRouteCandidate
from krelcode.contracts.gateway_decision import GatewayLayer
from krelcode.contracts.gateway_request import GatewayContext, LLMGatewayRequest, LLMGatewayRoute
from krelcode.contracts.gateway_ports import ProviderHealthPort, GatewayQuotaPort
from krelcode.core.tokens import estimate_text_tokens
from krelcode.core.messages import ImageBlock, Message
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, LLMProvider, PreparedLLMRequest, TextDelta, ThinkingDelta, ToolCallArgumentsDelta, ToolCallReady, ToolCallStartedDelta, ToolSpec, supports_keyword_argument
from krelcode.decision.llm.streaming import StreamDeadlineExceeded, StreamIdleTimeout


RequestPolicy = Callable[[LLMGatewayRequest], tuple[bool, str]]

_COST_CLASS_ORDER = {
    "free": 0,
    "economy": 1,
    "low": 1,
    "standard": 2,
    "premium": 3,
    "frontier": 4,
}
_CAPABILITY_ALIASES = {
    "image": "images",
    "vision": "images",
    "image_input": "images",
    "tool": "tools",
    "tool_calls": "tools",
    "thinking": "reasoning",
    "reasoning_content": "reasoning",
    "prompt_cache": "cache",
    "caching": "cache",
}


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


def idempotency_key_for_context(context: GatewayContext) -> str:
    """Return the stable provider request key for one logical model call."""
    business_key = str(
        getattr(context, "idempotency_key", "")
        or context.metadata.get("idempotency_key")
        or ""
    ).strip()
    if not business_key:
        return ""
    request_id = str(context.request_id or context.turn_id or "").strip()
    if request_id:
        return f"{business_key}:{request_id}"
    return business_key


def prepare_provider(
    provider: LLMProvider,
    messages: Sequence[Message],
    tools: Optional[Sequence[ToolSpec]],
    evidence: Optional[EvidenceChannel],
    *,
    idempotency_key: str = "",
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
        prepared = prepared_provider.prepare_request(
            messages,
            tools,
            evidence=evidence,
        )
    else:
        prepared = prepared_provider.prepare_request(messages, tools)
    key = str(idempotency_key or "").strip()
    if not key:
        return prepared
    return replace(
        prepared,
        headers={
            **dict(prepared.headers),
            "Idempotency-Key": key,
        },
    )


def eligible_candidates(
    route: LLMGatewayRoute,
    request: LLMGatewayRequest,
    *,
    providers: Mapping[str, LLMProvider],
    health: ProviderHealthPort | None,
    messages: Sequence[Message] = (),
    tools: Optional[Sequence[ToolSpec]] = None,
    evidence: Optional[EvidenceChannel] = None,
    authorized_providers: Sequence[str] | None = None,
) -> tuple[str, ...]:
    output: list[tuple[int, float, float, float, int, int, str]] = []
    estimated_tokens = (
        request.estimated_input_tokens + request.estimated_output_tokens)
    required_tags = request_capabilities(
        request,
        messages=messages,
        tools=tools,
        evidence=evidence,
    )
    authorized = (
        frozenset(str(item) for item in authorized_providers)
        if authorized_providers is not None else None
    )
    for order, name in enumerate(
        (route.provider_name, *route.fallback_providers)
    ):
        if authorized is not None and name not in authorized:
            continue
        provider = providers.get(name)
        if provider is None:
            continue
        if health is not None and not health.is_available(name):
            continue
        route_candidate = _route_candidate(route, name)
        model = (
            route_candidate.model
            if route_candidate is not None and route_candidate.model
            else candidate_model(provider, request)
        )
        region = str(
            request.context.metadata.get("provider_region") or "")
        if not provider_supports_request(
            provider,
            request,
            model=model,
            estimated_tokens=estimated_tokens,
            required_tags=required_tags,
            region=region,
            messages=messages,
            tools=tools,
            evidence=evidence,
        ):
            continue
        quality_score = (
            route_candidate.quality_score
            if route_candidate is not None
            else _provider_quality_score(provider)
        )
        if quality_score < requested_quality_floor(request, route):
            continue
        cost_order = cost_class_order(
            route_candidate.cost_class
            if route_candidate is not None
            else str(getattr(
                provider.capabilities, "cost_class", "standard"))
        )
        weight = (
            route_candidate.weight
            if route_candidate is not None
            else max(1, int(getattr(provider, "route_weight", 1)))
        )
        historical = _routing_score(health, name)
        output.append((
            cost_order,
            -historical[0],
            historical[1],
            historical[2],
            -weight,
            order,
            name,
        ))
    output.sort(key=lambda item: item[:-1])
    return tuple(item[-1] for item in output)


def requested_quality_floor(
    request: LLMGatewayRequest,
    route: LLMGatewayRoute | None = None,
) -> float:
    floor = (
        route.model_route.quality_floor
        if route is not None and route.model_route is not None else 0.0
    )
    for source in (request.metadata, request.context.metadata):
        for key in ("minimum_quality_score", "minimum_model_quality"):
            value = source.get(key)
            if value is None:
                continue
            try:
                floor = max(floor, float(str(value)))
            except (TypeError, ValueError):
                continue
    return min(1.0, max(0.0, floor))


def request_capabilities(
    request: LLMGatewayRequest,
    *,
    messages: Sequence[Message] = (),
    tools: Optional[Sequence[ToolSpec]] = None,
    evidence: Optional[EvidenceChannel] = None,
) -> tuple[str, ...]:
    values = (
        *request.required_capabilities,
        *string_values(request.metadata.get(
            "required_provider_capabilities")),
        *string_values(request.context.metadata.get(
            "required_provider_capabilities")),
    )
    capabilities = {
        _CAPABILITY_ALIASES.get(item.strip().lower(), item.strip().lower())
        for item in values
        if item.strip()
    }
    if tools:
        capabilities.add("tools")
    capabilities.add("streaming")
    if any(_has_images(message) for message in messages):
        capabilities.add("images")
    if evidence is not None and evidence.enabled:
        capabilities.add("evidence")
    for source in (request.metadata, request.context.metadata):
        if _truthy_any(
            source,
            "reasoning",
            "enable_reasoning",
            "thinking",
            "enable_thinking",
        ):
            capabilities.add("reasoning")
        if _truthy_any(
            source,
            "prompt_cache",
            "cache",
            "enable_cache",
        ):
            capabilities.add("cache")
    return tuple(sorted(capabilities))


def provider_supports_request(
    provider: LLMProvider,
    request: LLMGatewayRequest,
    *,
    model: str,
    estimated_tokens: int,
    required_tags: Sequence[str],
    region: str,
    messages: Sequence[Message] = (),
    tools: Optional[Sequence[ToolSpec]] = None,
    evidence: Optional[EvidenceChannel] = None,
) -> bool:
    capabilities = provider.capabilities
    supports = getattr(capabilities, "supports_request", None)
    if callable(supports):
        try:
            if not supports(
                model=model,
                estimated_tokens=estimated_tokens,
                required_tags=(),
                region=region,
            ):
                return False
        except TypeError:
            return False
    tags = set(required_tags)
    tag_capabilities = set(string_values(
        getattr(capabilities, "capability_tags", ())))
    for capability in tags:
        supported = {
            "tools": bool(getattr(
                capabilities, "supports_tools", False)),
            "streaming": bool(getattr(
                capabilities, "supports_streaming", False)),
            "images": (
                bool(getattr(capabilities, "supports_images", False))
                or "images" in tag_capabilities
                or "vision" in tag_capabilities
            ),
            "reasoning": (
                bool(getattr(
                    capabilities, "supports_reasoning", False))
                or "reasoning" in tag_capabilities
                or "thinking" in tag_capabilities
            ),
            "cache": (
                bool(getattr(
                    capabilities, "supports_prompt_cache", False))
                or "cache" in tag_capabilities
                or "prompt_cache" in tag_capabilities
            ),
            "evidence": (
                not (evidence is not None and evidence.enabled)
                or bool(getattr(
                    capabilities, "supports_evidence_channel", False))
            ),
        }.get(capability, capability in tag_capabilities)
        if not supported:
            return False
    return True


def candidate_model(provider: LLMProvider, request: LLMGatewayRequest) -> str:
    if request.provider:
        return (
            request.model
            or str(getattr(provider, "model", "") or "")
        )
    return str(
        getattr(provider, "model", "")
        or request.model
        or ""
    )


def adapter_version(provider: object) -> str:
    value = str(
        getattr(provider, "adapter_version", "")
        or getattr(provider, "wire_version", "")
        or ""
    ).strip()
    if value:
        return value
    try:
        from krelcode import __version__
    except ImportError:
        return "unversioned"
    return f"krelcode/{__version__}"


def cost_class_order(value: str) -> int:
    normalized = str(value or "standard").strip().lower()
    return _COST_CLASS_ORDER.get(normalized, _COST_CLASS_ORDER["standard"])


def _route_candidate(
    route: LLMGatewayRoute,
    provider: str,
) -> ModelRouteCandidate | None:
    if route.model_route is None:
        return None
    for candidate in route.model_route.candidates:
        if candidate.provider == provider:
            return candidate
    return None


def _provider_quality_score(provider: LLMProvider) -> float:
    try:
        return min(1.0, max(
            0.0, float(getattr(provider, "quality_score", 0.0))))
    except (TypeError, ValueError):
        return 0.0


def _routing_score(
    health: ProviderHealthPort | None,
    provider: str,
) -> tuple[float, float, float]:
    if health is None:
        return (0.0, 0.0, 0.0)
    score = getattr(health, "routing_score", None)
    if not callable(score):
        return (0.0, 0.0, 0.0)
    try:
        values = tuple(float(item) for item in score(provider))
    except (TypeError, ValueError):
        return (0.0, 0.0, 0.0)
    if len(values) != 3:
        return (0.0, 0.0, 0.0)
    return values


def _has_images(message: Message) -> bool:
    if message.images:
        return True
    return any(
        isinstance(block, ImageBlock)
        for block in (message.tool_blocks or ())
    )


def _truthy_any(source: Mapping[str, object], *keys: str) -> bool:
    for key in keys:
        value = source.get(key)
        if isinstance(value, bool) and value:
            return True
        if isinstance(value, str) and value.strip().lower() not in (
            "", "0", "false", "off", "none", "disabled"
        ):
            return True
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value > 0:
                return True
    return False


async def with_idle_timeout(
    events: AsyncIterator[LLMEvent],
    idle_timeout_seconds: float,
    *,
    deadline_at: float | None = None,
) -> AsyncIterator[LLMEvent]:
    iterator = events.__aiter__()
    try:
        while True:
            try:
                timeout = (
                    idle_timeout_seconds
                    if idle_timeout_seconds > 0 else None)
                deadline_limited = False
                if deadline_at is not None:
                    remaining = deadline_at - time.time()
                    if remaining <= 0:
                        raise StreamDeadlineExceeded(
                            "LLM call deadline exceeded")
                    if timeout is None or remaining < timeout:
                        timeout = remaining
                        deadline_limited = True
                if timeout is not None:
                    next_task = asyncio.ensure_future(
                        iterator.__anext__())
                    try:
                        done, _pending = await asyncio.wait(
                            (next_task,), timeout=timeout)
                    except BaseException:
                        next_task.cancel()
                        raise
                    if not done:
                        next_task.cancel()
                        try:
                            await next_task
                        except asyncio.CancelledError:
                            pass
                        if (
                            deadline_limited
                            and deadline_at is not None
                            and time.time() >= deadline_at
                        ):
                            raise StreamDeadlineExceeded(
                                "LLM call deadline exceeded")
                        raise StreamIdleTimeout(
                            "LLM stream idle timeout")
                    event = next_task.result()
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
    quota: GatewayQuotaPort,
    layer: GatewayLayer = GatewayLayer.LLM,
) -> None:
    release = getattr(quota, "release", None)
    if callable(release):
        release(layer=layer)


def settle_quota(
    quota: GatewayQuotaPort,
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
    release_quota(quota, layer)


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
    "adapter_version",
    "candidate_model",
    "cost_class_order",
    "eligible_candidates",
    "estimate_input_tokens",
    "estimated_output_tokens",
    "fallback_names",
    "is_first_token",
    "prepare_provider",
    "provider_supports_request",
    "requested_quality_floor",
    "release_quota",
    "request_capabilities",
    "settle_quota",
    "string_values",
    "ttft_ms",
    "with_idle_timeout",
]
