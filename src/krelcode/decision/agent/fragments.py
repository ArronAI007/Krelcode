"""Compatibility facade for :mod:`krelcode.decision.agent.prompt.fragments`."""

from __future__ import annotations

from typing import Any

from .prompt import fragments as _impl
from .prompt.fragments import *  # noqa: F401,F403


def __getattr__(name: str) -> Any:
    return getattr(_impl, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_impl)))
