"""LLM provider construction."""

from __future__ import annotations

import argparse
from typing import Any, Callable, Dict, cast

from krelcode.contracts.gateway_routing_policy import ModelRoutingMode
from krelcode.core.errors import ConfigError
from krelcode.core.settings import Settings
from krelcode.core.messages import Message, ToolCall
from krelcode.scheduling.gateway.health import LocalProviderHealth
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.decision.llm.registry import ProviderSettings, create_provider, resolve_settings
from krelcode.decision.llm.cache import ResponseCache
from krelcode.decision.llm.retry import RetryingProvider, RetryPolicy, StaleCacheProvider
from .model_routing import (
    build_model_aliases,
    build_model_routing_plans,
    model_routing_mode,
    routing_provider_targets,
)


def _default_log(message: str) -> None:
    print(message)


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
    if mode is not ModelRoutingMode.OFF:
        providers: dict[str, LLMProvider] = {
            str(settings.provider): provider,
        }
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
        metrics = InMemoryGatewayMetrics()
        health = LocalProviderHealth()
        gateway = gateway_factory(
            providers,
            default_provider=str(settings.provider),
            model_aliases=aliases,
            model_routing_plans=plans,
            routing_mode=mode,
            metrics=metrics,
            health=health,
            max_total_attempts=max(1, int(args.retries) + 1),
            max_attempts_per_target=1,
        )
        return _with_stale_cache(gateway, config)
    if args.retries > 0:

        def on_retry(attempt: int, delay: float, error: BaseException) -> None:
            log(
                f"[retry] LLM 调用失败（{type(error).__name__}: {error}），"
                f"第 {attempt} 次重试，{delay:g}s 后…"
            )

        provider = RetryingProvider(
            provider, RetryPolicy(max_retries=args.retries), on_retry=on_retry
        )
    return _with_stale_cache(provider, config)


def _with_stale_cache(provider: LLMProvider, config: Dict[str, Any]) -> LLMProvider:
    if not Settings.from_config(config).runtime.stale_cache_fallback:
        return provider
    return StaleCacheProvider(provider, ResponseCache())
