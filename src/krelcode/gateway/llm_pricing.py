"""Catalog price lookup and usage cost calculation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Optional
from krelcode.contracts.budget import PriceVersion
from krelcode.core.pricing import price_quote as _price_quote


def _catalog_price_version(model: str) -> Optional[PriceVersion]:
    quote = _price_quote(model)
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


def _cost_for_usage(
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
