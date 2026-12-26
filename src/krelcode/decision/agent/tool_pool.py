"""Compatibility facade for :mod:`krelcode.decision.agent.turn.tool.tool_pool`."""

from __future__ import annotations

from typing import Any

from .turn.tool import tool_pool as _impl
from .turn.tool.tool_pool import *


def __getattr__(name: str) -> Any:
    return getattr(_impl, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_impl)))
