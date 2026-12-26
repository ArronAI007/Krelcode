"""压缩摘要的模型选择与注入（不改 ``ContextManager`` 的构造签名）。

为什么单独成模块：``compression.py`` 已到体积上限，而"用哪个模型做摘要"是一组独立
策略（谁生效、失败怎么回退、按谁的窗口算预算），需要独立可测。

用法（组合根）：
    choice = use_summary_model(manager, cheap_llm, provider="openai",
                               model="gpt-4o-mini", window_tokens=128_000)
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

from krelcode.decision.llm.base import LLMProvider

from .compression import MAX_SUMMARY_INPUT_TOKENS
from .summary_chunking import SummaryModelState, SummarySurface

__all__ = [
    "SummaryModelChoice",
    "summary_model_choice",
    "use_summary_model",
]

MIN_SUMMARY_INPUT_TOKENS = 1_000


@dataclass(frozen=True)
class SummaryModelChoice:
    """本次压缩实际使用的模型（事件与面板据此如实报告）。"""

    provider: str = ""
    model: str = ""
    source: str = "main"  # main | configured | fallback
    reason: str = ""
    tokens: int = 0

    @property
    def is_configured(self) -> bool:
        return self.source == "configured"

    def as_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "reason": self.reason,
            "tokens": self.tokens,
        }


def summary_input_budget(window_tokens: Optional[int]) -> int:
    """摘要输入预算必须按**实际使用的模型**窗口算（分块大小由它决定）。"""
    if not window_tokens:
        return MAX_SUMMARY_INPUT_TOKENS
    return max(
        MIN_SUMMARY_INPUT_TOKENS,
        min(MAX_SUMMARY_INPUT_TOKENS, int(window_tokens) // 4),
    )


def use_summary_model(
    manager: object,
    llm: LLMProvider,
    *,
    provider: str = "",
    model: str = "",
    window_tokens: Optional[int] = None,
) -> SummaryModelChoice:
    """把便宜模型装到 manager 上，主模型留作回退（一次失败即回退一次）。"""
    surface = getattr(manager, "summary_surface", None)
    if not isinstance(surface, SummarySurface):
        raise TypeError("manager has no SummarySurface")
    main_llm = surface.llm
    state = surface.state
    state.provider = provider
    state.model = model
    state.source = "configured"
    state.reason = ""
    setattr(manager, "summary_surface", replace(
        surface,
        llm=llm,
        fallback_llm=main_llm,
        state=state,
    ))
    setattr(manager, "summary_input_tokens",
            summary_input_budget(window_tokens))
    return SummaryModelChoice(
        provider=provider, model=model, source="configured")


def mark_configured_failure(
    manager: object,
    provider: str,
    model: str,
    reason: str,
) -> SummaryModelChoice:
    """配置了但构造失败：把事实写进 state（source 不得冒充 "main"）。"""
    surface = getattr(manager, "summary_surface", None)
    state = getattr(surface, "state", None)
    if isinstance(state, SummaryModelState):
        state.source = "configured_failed"
        state.provider = provider
        state.model = model
        state.reason = reason or "error"
    return summary_model_choice(manager)


def summary_model_choice(manager: object) -> SummaryModelChoice:
    """读回当前模型身份（未配置时 ``source="main"``）。"""
    surface = getattr(manager, "summary_surface", None)
    state = getattr(surface, "state", None)
    if not isinstance(state, SummaryModelState):
        return SummaryModelChoice()
    sink = getattr(surface, "on_usage", None)
    # 本次压缩的增量（UsageSink.begin_scope 在压缩开始时打点），不是进程累计
    tokens = int(getattr(sink, "scope_tokens", 0) or 0)
    return SummaryModelChoice(
        provider=state.provider,
        model=state.model,
        source=state.source,
        reason=state.reason,
        tokens=tokens,
    )
