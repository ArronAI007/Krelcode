"""Bounded browser session control with Environment ownership."""

from __future__ import annotations

import importlib.util
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from krelcode.execution.web.http import SafeHttpClient
from .backend import (
    BrowserBackend,
    BrowserOptions,
    BrowserPage,
    BrowserSessionError,
    SESSION_ID_RE,
    PlaywrightBrowserBackend,
    StaticBrowserBackend,
    _bounded_chars,
    _validate_environment_id,
    _validate_session_id,
)


@dataclass
class BrowserRuntime:
    options: BrowserOptions
    backend: BrowserBackend
    _sessions: dict[str, float] = field(default_factory=dict)
    _session_environments: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_options(
        cls,
        options: BrowserOptions,
        *,
        http: Optional[SafeHttpClient] = None,
        backend: Optional[BrowserBackend] = None,
    ) -> "BrowserRuntime":
        client = http or options.http_client()
        selected = backend
        if selected is None:
            name = options.backend
            if name == "auto":
                name = (
                    "playwright"
                    if importlib.util.find_spec("playwright") is not None
                    else "static"
                )
            if name == "playwright":
                selected = PlaywrightBrowserBackend(
                    client,
                    max_bytes=options.max_bytes,
                    timeout=options.timeout,
                )
            else:
                selected = StaticBrowserBackend(
                    client,
                    max_bytes=options.max_bytes,
                    allowed_ports=options.allowed_ports,
                    allow_private=options.allow_private,
                )
        return cls(options=options, backend=selected)

    @property
    def backend_name(self) -> str:
        return self.backend.name

    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset(self.backend.capabilities)

    session_ids = property(lambda self: tuple(sorted(self._sessions)))

    async def open(
        self,
        url: str,
        *,
        max_chars: Optional[int] = None,
        environment_id: str = "",
    ) -> BrowserPage:
        await self._prune()
        if len(self._sessions) >= self.options.max_sessions:
            raise BrowserSessionError(
                f"浏览器会话达到上限 {self.options.max_sessions}；请先关闭一个会话")
        environment_id = _validate_environment_id(environment_id)
        session_id = self._next_session_id()
        page = await self.backend.open(
            session_id,
            url,
            max_chars=_bounded_chars(
                max_chars, self.options.max_text_chars),
        )
        self._sessions[session_id] = time.monotonic()
        self._session_environments[session_id] = environment_id
        return page

    async def snapshot(
        self,
        session_id: str,
        *,
        max_chars: Optional[int] = None,
        environment_id: str = "",
    ) -> BrowserPage:
        await self._touch(session_id, environment_id=environment_id)
        return await self.backend.snapshot(
            session_id,
            max_chars=_bounded_chars(
                max_chars, self.options.max_text_chars),
        )

    async def click(
        self,
        session_id: str,
        element_id: str,
        *,
        environment_id: str = "",
    ) -> BrowserPage:
        await self._touch(session_id, environment_id=environment_id)
        return await self.backend.click(session_id, element_id)

    async def fill(
        self,
        session_id: str,
        element_id: str,
        value: str,
        *,
        environment_id: str = "",
    ) -> BrowserPage:
        await self._touch(session_id, environment_id=environment_id)
        return await self.backend.fill(session_id, element_id, value)

    async def screenshot(
        self,
        session_id: str,
        path: Path,
        *,
        full_page: bool = False,
        environment_id: str = "",
    ) -> dict[str, Any]:
        await self._touch(session_id, environment_id=environment_id)
        return await self.backend.screenshot(
            session_id,
            path,
            full_page=full_page,
            max_bytes=self.options.screenshot_max_bytes,
        )

    async def download(
        self,
        session_id: str,
        element_id: str,
        path: Path,
        *,
        environment_id: str = "",
    ) -> dict[str, Any]:
        await self._touch(session_id, environment_id=environment_id)
        return await self.backend.download(
            session_id,
            element_id,
            path,
            max_bytes=self.options.download_max_bytes,
        )

    async def upload(
        self,
        session_id: str,
        element_id: str,
        path: Path,
        *,
        environment_id: str = "",
    ) -> dict[str, Any]:
        await self._touch(session_id, environment_id=environment_id)
        if path.stat().st_size > self.options.upload_max_bytes:
            raise BrowserSessionError(
                f"上传文件超过大小上限 {self.options.upload_max_bytes} bytes")
        return await self.backend.upload(session_id, element_id, path)

    async def close(
        self,
        session_id: str,
        *,
        environment_id: str = "",
    ) -> bool:
        await self._prune()
        self._require_owned_session(session_id, environment_id)
        closed = await self.backend.close(session_id)
        self._sessions.pop(session_id, None)
        self._session_environments.pop(session_id, None)
        return closed

    async def close_environment(self, environment_id: str) -> tuple[str, ...]:
        environment_id = _validate_environment_id(environment_id)
        if not environment_id:
            return ()
        session_ids = tuple(
            session_id
            for session_id, owner in self._session_environments.items()
            if owner == environment_id
        )
        closed: list[str] = []
        for session_id in session_ids:
            if await self.close(
                session_id, environment_id=environment_id):
                closed.append(session_id)
        return tuple(closed)

    async def close_all(self) -> None:
        for session_id in tuple(self._sessions):
            try:
                await self.backend.close(session_id)
            except Exception:
                pass
        self._sessions.clear()
        self._session_environments.clear()

    async def _touch(
        self,
        session_id: str,
        *,
        environment_id: str = "",
    ) -> None:
        _validate_session_id(session_id)
        await self._prune()
        if session_id not in self._sessions:
            raise BrowserSessionError(
                f"浏览器会话不存在或已过期: {session_id}")
        self._require_owned_session(session_id, environment_id)
        self._sessions[session_id] = time.monotonic()

    async def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            session_id
            for session_id, touched in self._sessions.items()
            if now - touched > self.options.session_ttl
        ]
        for session_id in expired:
            self._sessions.pop(session_id, None)
            self._session_environments.pop(session_id, None)
            try:
                await self.backend.close(session_id)
            except Exception:
                pass

    def _require_owned_session(
        self,
        session_id: str,
        environment_id: str,
    ) -> None:
        _validate_session_id(session_id)
        owner = self._session_environments.get(session_id, "")
        expected = _validate_environment_id(environment_id)
        if expected and owner != expected:
            raise BrowserSessionError(
                f"浏览器会话不属于当前 Environment: {session_id}")

    def _next_session_id(self) -> str:
        used = {
            int(value[1:])
            for value in self._sessions
            if SESSION_ID_RE.fullmatch(value)
        }
        candidate = 1
        while candidate in used:
            candidate += 1
        return f"b{candidate}"


__all__ = ["BrowserRuntime"]
