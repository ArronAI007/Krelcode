"""Trace identifier and entropy helpers.

Span/trace identifiers need OS entropy, which is execution semantics rather
than a data contract. ``contracts.trace`` therefore keeps the DTOs and imports
these helpers from ``core``; the contract layer stays free of ``os``/``urandom``.

``is_trace_id`` lives here too: both the projection layer and the audit writers
need "is this a W3C trace id?" without constructing (and catching exceptions
from) ``TraceContext``.
"""

from __future__ import annotations

import os
import re

__all__ = ["is_span_id", "is_trace_id", "new_span_id", "new_trace_seed"]

_HEX = re.compile(r"^[0-9a-f]+$")


def new_trace_seed(size: int = 32) -> str:
    """Return a hex seed suitable for a root trace identifier."""
    return os.urandom(size).hex()


def new_span_id(size: int = 8) -> str:
    """Return a hex span identifier."""
    return os.urandom(size).hex()


def _is_hex(value: str, length: int) -> bool:
    return len(value) == length and bool(_HEX.match(value)) and value != "0" * length


def is_trace_id(value: object) -> bool:
    """True when ``value`` can be used as a W3C trace id (32 hex, not all zero)."""
    return _is_hex(str(value or "").strip().lower(), 32)


def is_span_id(value: object) -> bool:
    """True when ``value`` can be used as a span id (16 hex, not all zero)."""
    return _is_hex(str(value or "").strip().lower(), 16)
