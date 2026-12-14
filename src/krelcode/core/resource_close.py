"""Ordered cleanup for async runtime resources."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol


class CloseableResource(Protocol):
    @property
    def resource_name(self) -> str: ...

    async def close(self) -> None: ...


async def close_resources(
    resources: Sequence[CloseableResource],
) -> tuple[str, ...]:
    errors: list[str] = []
    for resource in reversed(resources):
        try:
            await resource.close()
        except Exception as exc:
            errors.append(
                f"{resource.resource_name}: {type(exc).__name__}: {exc}")
    return tuple(errors)


__all__ = ["CloseableResource", "close_resources"]
