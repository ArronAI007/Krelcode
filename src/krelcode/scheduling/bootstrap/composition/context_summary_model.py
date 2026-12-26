"""解析 `[context] compact_summary_model` 并构造压缩摘要用的 provider。

设计约束：
- 只换 model，provider 沿用主 provider（显式配置，不自动猜"更便宜"）；
- 构造失败**不静默**：返回原因，由调用方回退主模型并把事实暴露出去；
- 摘要输入预算按**实际模型**窗口收紧（分块大小由它决定）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from krelcode.decision.agent.pricing import default_budget_for
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.registry import create_provider, resolve_settings

__all__ = [
    "SummaryModelTarget",
    "apply_configured_summary_model",
    "resolve_summary_model",
]


@dataclass(frozen=True)
class SummaryModelTarget:
    """解析结果：要么可用（provider 非空），要么带原因失败。"""

    provider: Optional[LLMProvider] = None
    provider_name: str = ""
    model: str = ""
    window_tokens: Optional[int] = None
    error: str = ""

    @property
    def usable(self) -> bool:
        return self.provider is not None


def resolve_summary_model(
    settings: object,
    config: Mapping[str, Any],
    main_provider: str,
    *,
    base_url: str = "",
) -> SummaryModelTarget:
    """按配置构造便宜模型 provider；未配置时返回空目标（不是错误）。"""
    context = getattr(settings, "context", None)
    model = str(getattr(context, "compact_summary_model", "") or "").strip()
    if not model:
        return SummaryModelTarget()
    provider_name, model_name = _split_spec(model, main_provider)
    try:
        resolved = resolve_settings(
            provider=provider_name,
            model=model_name,
            base_url=base_url or None,
            config=dict(config),
        )
        provider = create_provider(resolved)
    except Exception as exc:  # 配置写错不该让启动崩掉
        return SummaryModelTarget(
            provider_name=provider_name, model=model_name,
            error=f"{type(exc).__name__}: {exc}")
    return SummaryModelTarget(
        provider=provider,
        provider_name=provider_name,
        model=model_name,
        window_tokens=default_budget_for(model_name),
    )


def apply_configured_summary_model(
    manager: object,
    settings: object,
    config: Mapping[str, Any],
    main_llm: LLMProvider,
    *,
    base_url: str = "",
) -> SummaryModelTarget:
    """组合根调用：未配置则原样返回；配置了就把便宜模型装上去。"""
    target = resolve_summary_model(
        settings,
        config,
        str(getattr(main_llm, "name", "") or ""),
        base_url=base_url,
    )
    if target.error:
        from krelcode.decision.agent.context.summary_model import mark_configured_failure
        mark_configured_failure(
            manager, target.provider_name, target.model, target.error)
        return target
    if target.usable and target.provider is not None:
        from krelcode.decision.agent.context.summary_model import use_summary_model
        use_summary_model(
            manager,
            target.provider,
            provider=target.provider_name,
            model=target.model,
            window_tokens=target.window_tokens,
        )
    return target


def _split_spec(spec: str, main_provider: str) -> tuple[str, str]:
    if "/" in spec:
        provider_name, model_name = spec.split("/", 1)
        return provider_name.strip(), model_name.strip()
    return main_provider, spec
