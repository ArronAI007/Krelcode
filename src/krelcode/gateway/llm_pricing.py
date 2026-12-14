"""Catalog price lookup and usage cost calculation."""

from __future__ import annotations

from typing import Optional
from krelcode.contracts.budget import PriceVersion
from krelcode.core.pricing import (
    cost_for_usage as _cost_for_usage,
    price_quote as _price_quote,
)

__all__ = ["_catalog_price_version", "_cost_for_usage"]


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
