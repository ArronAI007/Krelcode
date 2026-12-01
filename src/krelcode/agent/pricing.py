"""Agent-facing pricing facade over the shared core catalog."""

from __future__ import annotations

from typing import Mapping, Optional

from ..contracts.budget import BillingEstimate, PriceVersion
from ..core.pricing import (
    BUDGET_RATIO,
    CACHE_CREATION_FACTOR,
    CACHE_READ_FACTOR,
    CONTEXT_WINDOWS,
    PRICE_CATALOG_ID,
    PRICE_CATALOG_VERSION,
    PRICING,
    default_budget_for,
    estimate_cost,
    match_context_window,
    match_pricing,
    price_quote,
)


def cost_for_usage(
    version: PriceVersion,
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


def price_version(model: Optional[str]) -> Optional[PriceVersion]:
    quote = price_quote(model)
    if quote is None:
        return None
    return PriceVersion(
        catalog_id=quote.catalog_id,
        version=quote.version,
        model=quote.model,
        input_per_million=quote.input_per_million,
        output_per_million=quote.output_per_million,
        cache_read_factor=quote.cache_read_factor,
        cache_creation_factor=quote.cache_creation_factor,
        source_digest=quote.source_digest,
    )


def estimate_billing(
    model: Optional[str],
    *,
    input_tokens: int,
    max_output_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> Optional[BillingEstimate]:
    version = price_version(model)
    quote = price_quote(model)
    if version is None or quote is None:
        return None
    input_tokens = max(0, int(input_tokens))
    max_output_tokens = max(0, int(max_output_tokens))
    cache_read = max(0, int(cache_read_tokens))
    cache_creation = max(0, int(cache_creation_tokens))
    max_tokens = (
        input_tokens
        + max_output_tokens
        + cache_read
        + cache_creation
    )
    cost = cost_for_usage(version, {
        "input_tokens": input_tokens,
        "output_tokens": max_output_tokens,
        "cache_read": cache_read,
        "cache_creation": cache_creation,
    })
    return BillingEstimate(
        max_billable_tokens=max_tokens,
        max_billable_cost_usd=cost,
        price_version=version,
        input_tokens=input_tokens,
        max_output_tokens=max_output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
    )


__all__ = [
    "BUDGET_RATIO",
    "CACHE_CREATION_FACTOR",
    "CACHE_READ_FACTOR",
    "CONTEXT_WINDOWS",
    "PRICE_CATALOG_ID",
    "PRICE_CATALOG_VERSION",
    "PRICING",
    "cost_for_usage",
    "default_budget_for",
    "estimate_billing",
    "estimate_cost",
    "match_context_window",
    "match_pricing",
    "price_quote",
    "price_version",
]
