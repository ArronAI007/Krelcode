"""LLM provider construction."""

from __future__ import annotations

import argparse
from typing import Any, Callable, Dict, Optional, cast

from krelcode.contracts.gateway_decision import GatewayQuota
from krelcode.contracts.gateway_ports import GatewayMetricsPort, GatewayQuotaPort
from krelcode.contracts.gateway_routing_policy import ModelRoutingMode
from krelcode.core.errors import ConfigError
from krelcode.core.settings import Settings
from krelcode.core.messages import Message, ToolCall
from krelcode.scheduling.gateway.health import LocalProviderHealth
from krelcode.scheduling.gateway.llm_recovery import OfflineBatchRunner
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.quota import InMemoryGatewayQuota
from krelcode.scheduling.gateway.quota_models import AdaptiveConcurrencyLimiter
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.decision.llm.registry import ProviderSettings, create_provider, resolve_settings
from krelcode.decision.llm.cache import ResponseCache
from krelcode.decision.llm.retry import StaleCacheProvider
from .model_routing import (
    build_model_aliases,
    build_model_routing_plans,
    model_routing_mode,
    routing_provider_targets,
)


def _default_log(message: str) -> None:
    print(message)


def build_adaptive_concurrency(
    config: Dict[str, Any],
) -> AdaptiveConcurrencyLimiter:
    quota_settings = Settings.from_config(config).gateway.quota
    return AdaptiveConcurrencyLimiter(
        enabled=quota_settings.adaptive_concurrency_enabled,
        min_concurrency=quota_settings.adaptive_min_concurrency,
        initial_concurrency=quota_settings.adaptive_initial_concurrency,
        max_concurrency=quota_settings.adaptive_max_concurrency,
        increase_after_successes=(
            quota_settings.adaptive_increase_after_successes),
        decrease_factor=quota_settings.adaptive_decrease_factor,
    )


def build_gateway_quota(
    config: Dict[str, Any],
    *,
    adaptive_limiter: AdaptiveConcurrencyLimiter | None = None,
) -> Optional[GatewayQuotaPort]:
    """Build the shared single-user gateway quota from typed settings."""
    quota_settings = Settings.from_config(config).gateway.quota
    if not quota_settings.enabled:
        return None
    policy = GatewayQuota(
        max_concurrent=quota_settings.max_concurrent,
        max_requests_per_minute=quota_settings.max_requests_per_minute,
        max_tokens_per_minute=quota_settings.max_tokens_per_minute,
        max_cost_usd_per_task=(
            quota_settings.max_cost_usd_per_task
            if quota_settings.max_cost_usd_per_task > 0 else None
        ),
    )
    limiter = (
        adaptive_limiter
        or build_adaptive_concurrency(config)
    )
    return InMemoryGatewayQuota(
        policy,
        window_seconds=quota_settings.window_seconds,
        provider_max_requests_per_minute=(
            quota_settings.provider_max_requests_per_minute),
        provider_max_tokens_per_minute=(
            quota_settings.provider_max_tokens_per_minute),
        priority_reserve_ratio=quota_settings.priority_reserve_ratio,
        adaptive_limiter=limiter,
    )


def gateway_quota_of(
    provider: LLMProvider,
) -> Optional[GatewayQuotaPort]:
    """Return the shared gateway quota carried by a built LLM provider."""
    value = getattr(provider, "quota", None)
    return value if isinstance(value, InMemoryGatewayQuota) else None


def response_cache_of(
    provider: LLMProvider,
) -> Optional[ResponseCache]:
    """Return the shared exact-response cache carried by a built provider."""
    value = getattr(provider, "response_cache", None)
    return value if isinstance(value, ResponseCache) else None


def offline_batch_runner_of(
    provider: LLMProvider,
    *,
    store: Optional[object] = None,
) -> OfflineBatchRunner:
    """Return the shared offline batch runner carried by a built provider."""
    getter = getattr(provider, "offline_batch_runner", None)
    if not callable(getter):
        raise ConfigError("当前 provider 不支持 provider-native offline batch")
    return cast(OfflineBatchRunner, getter(
        cache=response_cache_of(provider), store=store))


def build_scoped_llm_gateway(
    provider_name: str,
    provider: LLMProvider,
    *,
    quota: GatewayQuotaPort,
    metrics: Optional[GatewayMetricsPort] = None,
    retries: int = 0,
    response_cache: Optional[ResponseCache] = None,
) -> LLMProvider:
    """Wrap a per-agent/switch provider while sharing process quota/cache."""
    gateway: LLMProvider = cast(LLMProvider, LLMGateway(
        {provider_name: provider},
        default_provider=provider_name,
        routing_mode=ModelRoutingMode.OFF,
        metrics=metrics,
        quota=quota,
        max_total_attempts=max(1, int(retries) + 1),
        max_attempts_per_target=max(1, int(retries) + 1),
        retry_base_delay_seconds=1.0,
        retry_max_delay_seconds=30.0,
    ))
    if response_cache is not None:
        return cast(LLMProvider, StaleCacheProvider(gateway, response_cache))
    return gateway


def build_llm(
    args: argparse.Namespace,
    config: Dict[str, Any],
    log: Callable[[str], None] = _default_log,
    *,
    settings_factory: Callable[..., ProviderSettings] = resolve_settings,
    provider_factory: Callable[..., LLMProvider] = create_provider,
    gateway_factory: Callable[..., LLMProvider] = cast(
        Callable[..., LLMProvider], LLMGateway),
) -> LLMProvider:
    if args.provider == "mock" or args.mock:
        # 演示脚本：第一轮 LLM 决定调用 grep，拿到结果后给出最终回复
        return MockProvider(
            scripted=[
                Message.assistant(
                    tool_calls=[
                        ToolCall(
                            id="call_demo_1", name="grep",
                            arguments={"pattern": "krelcode"},
                        )
                    ]
                ),
                "（mock 演示）我刚通过 grep 工具搜索了工作区——这就是完整的 "
                "tool-call 循环：LLM 请求调用 → 审批 → 执行 → 结果回填 → LLM 总结。",
            ],
            fallback="[mock] 脚本已用完，但历史与工具循环依然正常工作。",
            chunk_size=12,  # 模拟流式分片
        )
    mode = model_routing_mode(
        getattr(args, "model_routing", None),
        config,
    )
    aliases = build_model_aliases(config) if mode is not ModelRoutingMode.OFF else {}
    plans = (
        build_model_routing_plans(config, aliases)
        if mode is not ModelRoutingMode.OFF else {}
    )
    if mode is not ModelRoutingMode.OFF and not plans:
        raise ConfigError(
            f"model routing mode={mode.value} 但没有配置 profiles")
    settings = settings_factory(
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
        config=config,
    )
    provider = provider_factory(settings)
    providers: dict[str, LLMProvider] = {
        str(settings.provider): provider,
    }
    if mode is not ModelRoutingMode.OFF:
        provider_models = routing_provider_targets(aliases)
        for provider_name, model in provider_models.items():
            if provider_name == settings.provider:
                base_model = str(getattr(provider, "model", "") or "")
                if base_model and model and base_model != model:
                    raise ConfigError(
                        "model routing 需要为每个模型档位使用独立 provider 名；"
                        f"{provider_name} 同时映射到 {base_model} 和 {model}")
                continue
            target_settings = settings_factory(
                provider=provider_name,
                model=model,
                base_url=(
                    args.base_url
                    if provider_name == settings.provider else None
                ),
                config=config,
            )
            providers[provider_name] = provider_factory(target_settings)
    quota = build_gateway_quota(config)
    adaptive = getattr(quota, "adaptive_limiter", None)
    metrics = InMemoryGatewayMetrics()
    health = LocalProviderHealth(
        adaptive_limiter=(
            adaptive if isinstance(adaptive, AdaptiveConcurrencyLimiter)
            else build_adaptive_concurrency(config)
        ),
    )
    gateway = gateway_factory(
        providers,
        default_provider=str(settings.provider),
        model_aliases=aliases,
        model_routing_plans=plans,
        routing_mode=mode,
        metrics=metrics,
        health=health,
        quota=quota,
        max_total_attempts=max(1, int(args.retries) + 1),
        max_attempts_per_target=(
            1 if mode is not ModelRoutingMode.OFF
            else max(1, int(args.retries) + 1)
        ),
        retry_base_delay_seconds=1.0,
        retry_max_delay_seconds=30.0,
    )
    return _with_stale_cache(gateway, config)


def _with_stale_cache(provider: LLMProvider, config: Dict[str, Any]) -> LLMProvider:
    if not Settings.from_config(config).runtime.stale_cache_fallback:
        return provider
    return StaleCacheProvider(provider, ResponseCache())
