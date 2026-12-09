"""Lightweight runtime defaults shared by CLI parsing and execution."""

from __future__ import annotations

DEFAULT_MAX_STEPS = 64
DEFAULT_CONTEXT_MAX_TOKENS = 100_000
DEFAULT_MAX_TOKENS = DEFAULT_CONTEXT_MAX_TOKENS

__all__ = ["DEFAULT_CONTEXT_MAX_TOKENS", "DEFAULT_MAX_STEPS", "DEFAULT_MAX_TOKENS"]
