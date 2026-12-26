"""Environment-scoped resource binding and cleanup."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from krelcode.contracts.environment import EnvironmentInstance


EnvironmentResourceBinder = Callable[
    [EnvironmentInstance],
    Optional[Awaitable[None]],
]


@dataclass(frozen=True)
class EnvironmentResource:
    resource_id: str
    kind: str
    close: Callable[[], Awaitable[None]]


class EnvironmentResourceRegistry:
    def __init__(self) -> None:
        self._resources: dict[str, dict[str, EnvironmentResource]] = {}
        self._binders: list[EnvironmentResourceBinder] = []
        self.last_errors: tuple[str, ...] = ()

    def add_binder(self, binder: EnvironmentResourceBinder) -> None:
        if binder not in self._binders:
            self._binders.append(binder)

    async def bind_environment(self, instance: EnvironmentInstance) -> None:
        for binder in tuple(self._binders):
            result = binder(instance)
            if inspect.isawaitable(result):
                await result

    def register(
        self,
        environment_id: str,
        *,
        resource_id: str,
        kind: str,
        close: Callable[[], Awaitable[None]],
    ) -> None:
        bucket = self._resources.setdefault(environment_id, {})
        bucket[resource_id] = EnvironmentResource(
            resource_id=resource_id,
            kind=kind,
            close=close,
        )

    def unregister(
        self,
        environment_id: str,
        resource_id: str,
    ) -> None:
        bucket = self._resources.get(environment_id)
        if bucket is None:
            return
        bucket.pop(resource_id, None)
        if not bucket:
            self._resources.pop(environment_id, None)

    def active_ids(self, environment_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._resources.get(environment_id, {})))

    async def close_environment(self, environment_id: str) -> tuple[str, ...]:
        bucket = self._resources.pop(environment_id, {})
        closed: list[str] = []
        errors: list[str] = []
        self.last_errors = ()
        for resource in bucket.values():
            try:
                await resource.close()
                closed.append(resource.resource_id)
            except Exception as exc:
                errors.append(
                    f"{resource.resource_id}: {type(exc).__name__}: {exc}")
                continue
        self.last_errors = tuple(errors)
        return tuple(closed)


def install_runtime_environment_binders(
    registry: EnvironmentResourceRegistry,
    *,
    browser: object | None = None,
    lsp: object | None = None,
) -> None:
    """Bind process-backed resources to the Environment they belong to."""

    def bind(instance: EnvironmentInstance) -> None:
        environment_id = instance.instance_id
        browser_close = getattr(browser, "close_environment", None)
        if callable(browser_close):
            async def close_browser() -> None:
                await browser_close(environment_id)

            registry.register(
                environment_id,
                resource_id=f"browser:{environment_id}",
                kind="browser",
                close=close_browser,
            )
        lsp_close = getattr(lsp, "close_environment", None)
        if callable(lsp_close):
            async def close_lsp() -> None:
                await lsp_close(environment_id)

            registry.register(
                environment_id,
                resource_id=f"lsp:{environment_id}",
                kind="lsp",
                close=close_lsp,
            )

    registry.add_binder(bind)


__all__ = [
    "EnvironmentResource",
    "EnvironmentResourceBinder",
    "EnvironmentResourceRegistry",
    "install_runtime_environment_binders",
]
