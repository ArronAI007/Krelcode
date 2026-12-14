"""共享内置价目表与成本估算（USD / 1M tokens）。

注意：价格是**近似参考值**（官方定价随时间调整），用于 /cost、
预算预留和 JSON 输出的量级估算；最终账务以供应商账单对账为准。
未知模型返回 None——不估算、不造假。

模型匹配：精确匹配优先，其次最长前缀匹配
（gpt-4o-mini-2024-07-18 → gpt-4o-mini 而非 gpt-4o）。
缓存计价：cache_read 统一按输入价 10%、cache_creation 按 125%
（Anthropic 5 分钟 ephemeral 档；DeepSeek 实际 cache hit 约 2–3%，更便宜，量级估算足够）。
DeepSeek 现价分 peak/off-peak（peak=2×off-peak），上表取 off-peak 基准。
"""

from __future__ import annotations

import hashlib
import json
from typing import Dict, Mapping, Optional, Protocol, Tuple, TypeVar

from dataclasses import dataclass

# model → (input USD/1M, output USD/1M)，近似参考值，按需更新
PRICING: Dict[str, Tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-nano": (0.05, 0.20),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5": (1.25, 10.00),
    "o3-mini": (1.10, 4.40),
    "o4-mini": (1.10, 4.40),
    "claude-opus-4-1": (15.00, 75.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.0-flash": (0.10, 0.40),
    # DeepSeek 取 off-peak、缓存未命中为基准（peak=2×）；cache hit 约 2–3%
    "deepseek-flash": (0.15, 0.60),
    "deepseek-v4-pro": (0.66, 1.98),
}

CACHE_READ_FACTOR = 0.1       # 缓存命中折扣
CACHE_CREATION_FACTOR = 1.25  # 缓存写入溢价
PRICE_CATALOG_ID = "krelcode-builtin"
PRICE_CATALOG_VERSION = "2026.12"


@dataclass(frozen=True)
class PriceQuote:
    model: str
    input_per_million: float
    output_per_million: float
    cache_read_factor: float
    cache_creation_factor: float
    catalog_id: str = PRICE_CATALOG_ID
    version: str = PRICE_CATALOG_VERSION
    source_digest: str = ""


class PriceRates(Protocol):
    @property
    def input_per_million(self) -> float: ...

    @property
    def output_per_million(self) -> float: ...

    @property
    def cache_read_factor(self) -> float: ...

    @property
    def cache_creation_factor(self) -> float: ...

# model → 上下文窗口（tokens，近似参考值）
CONTEXT_WINDOWS: Dict[str, int] = {
    "gpt-4o-mini": 128_000,
    "gpt-4o": 128_000,
    "gpt-4.1-nano": 1_000_000,
    "gpt-4.1-mini": 1_000_000,
    "gpt-4.1": 1_000_000,
    "gpt-5-mini": 400_000,
    "gpt-5": 400_000,
    "o3-mini": 200_000,
    "o4-mini": 200_000,
    "claude-opus-4-1": 200_000,
    "claude-sonnet-4-5": 200_000,
    "claude-haiku-4-5": 200_000,
    "claude-3-5-haiku": 200_000,
    "gemini-2.5-pro": 1_000_000,
    "gemini-2.5-flash": 1_000_000,
    "gemini-2.0-flash": 1_000_000,
    "deepseek-flash": 1_000_000,
    "deepseek-v4-pro": 1_000_000,
}

# 自适应预算比例：留 25% 给输出与安全余量
BUDGET_RATIO = 0.75

_T = TypeVar("_T")


def _match_model(model: Optional[str], table: Mapping[str, _T]) -> Optional[_T]:
    """精确 → 最长前缀匹配（gpt-4o-mini-2024-07-18 → gpt-4o-mini 而非 gpt-4o）。"""
    if not model:
        return None
    if model in table:
        return table[model]
    best: Optional[str] = None
    for key in table:
        if model.startswith(key) and (best is None or len(key) > len(best)):
            best = key
    return table[best] if best else None


def match_pricing(model: Optional[str]) -> Optional[Tuple[float, float]]:
    return _match_model(model, PRICING)


def match_context_window(model: Optional[str]) -> Optional[int]:
    """模型上下文窗口（tokens）；未知返回 None。"""
    return _match_model(model, CONTEXT_WINDOWS)


def default_budget_for(model: Optional[str]) -> Optional[int]:
    """自适应压缩预算：窗口 × BUDGET_RATIO；未知模型返回 None（由调用方兜底）。"""
    window = match_context_window(model)
    return int(window * BUDGET_RATIO) if window else None


def estimate_cost(model: Optional[str], usage: Dict[str, int]) -> Optional[float]:
    """按价目表估算单次调用成本（USD）；未知模型返回 None。"""
    pricing = match_pricing(model)
    if pricing is None:
        return None
    p_in, p_out = pricing
    inp = int(usage.get("input_tokens", 0) or 0)
    outp = int(usage.get("output_tokens", 0) or 0)
    cache_read = int(usage.get("cache_read", 0) or 0)
    cache_creation = int(usage.get("cache_creation", 0) or 0)
    return (
        inp * p_in
        + cache_read * p_in * CACHE_READ_FACTOR
        + cache_creation * p_in * CACHE_CREATION_FACTOR
        + outp * p_out
    ) / 1_000_000


def price_quote(model: Optional[str]) -> Optional[PriceQuote]:
    pricing = match_pricing(model)
    if pricing is None:
        return None
    p_in, p_out = pricing
    source = json.dumps(
        {
            "catalog": PRICE_CATALOG_ID,
            "version": PRICE_CATALOG_VERSION,
            "model": str(model or ""),
            "input_per_million": p_in,
            "output_per_million": p_out,
            "cache_read_factor": CACHE_READ_FACTOR,
            "cache_creation_factor": CACHE_CREATION_FACTOR,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return PriceQuote(
        model=str(model or ""),
        input_per_million=p_in,
        output_per_million=p_out,
        cache_read_factor=CACHE_READ_FACTOR,
        cache_creation_factor=CACHE_CREATION_FACTOR,
        source_digest=hashlib.sha256(source).hexdigest(),
    )


def cost_for_usage(
    version: PriceRates,
    usage: Mapping[str, int],
) -> float:
    input_tokens = max(0, int(usage.get("input_tokens", 0) or 0))
    output_tokens = max(0, int(usage.get("output_tokens", 0) or 0))
    cache_read = max(0, int(usage.get("cache_read", 0) or 0))
    cache_creation = max(0, int(usage.get("cache_creation", 0) or 0))
    return (
        input_tokens * version.input_per_million
        + output_tokens * version.output_per_million
        + cache_read * version.input_per_million
        * version.cache_read_factor
        + cache_creation * version.input_per_million
        * version.cache_creation_factor
    ) / 1_000_000


__all__ = [
    "BUDGET_RATIO",
    "CACHE_CREATION_FACTOR",
    "CACHE_READ_FACTOR",
    "CONTEXT_WINDOWS",
    "PRICE_CATALOG_ID",
    "PRICE_CATALOG_VERSION",
    "PRICING",
    "PriceRates",
    "PriceQuote",
    "cost_for_usage",
    "default_budget_for",
    "estimate_cost",
    "match_context_window",
    "match_pricing",
    "price_quote",
]
