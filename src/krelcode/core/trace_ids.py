"""Trace identifier and entropy helpers.

Span/trace identifiers need OS entropy, which is execution semantics rather
than a data contract. ``contracts.trace`` therefore keeps the DTOs and imports
these helpers from ``core``; the contract layer stays free of ``os``/``urandom``.
"""

from __future__ import annotations

import os

__all__ = ["new_span_id", "new_trace_seed"]


def new_trace_seed(size: int = 32) -> str:
    """Return a hex seed suitable for a root trace identifier."""
    return os.urandom(size).hex()


def new_span_id(size: int = 8) -> str:
    """Return a hex span identifier."""
    return os.urandom(size).hex()
