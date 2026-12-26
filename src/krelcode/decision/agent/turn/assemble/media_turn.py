"""Non-blocking media-memory side effects for turn and tool boundaries."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Protocol, Sequence

from krelcode.decision.agent.turn.assemble.dependencies import AgentDependencies
from krelcode.core.events import ErrorOccurred
from krelcode.core.events import AgentEvent
from krelcode.contracts.tool import ToolResult
from krelcode.core.messages import ImageRef, ToolCall
from krelcode.contracts.tool import ToolContext

from .runtime_services import MediaMemoryServicePort


class UserImageTurnHost(Protocol):
    dependencies: AgentDependencies
    _current_turn_id: str
    _turn_tool_context: ToolContext

    def _emit(self, event: AgentEvent) -> Awaitable[None]: ...

    @property
    def current_task_id(self) -> str: ...


async def ingest_user_images(
    service: MediaMemoryServicePort | None,
    images: Sequence[ImageRef],
    *,
    user_input: str,
    task_id: str,
    turn_id: str,
    tool_context: ToolContext,
) -> str:
    if service is None or not images:
        return ""
    principal = tool_context.principal
    try:
        await asyncio.to_thread(
            service.ingest_image_refs,
            tuple(images),
            related_text=user_input,
            task_id=task_id,
            turn_id=turn_id,
            session_id=tool_context.runtime.session_id or "",
            project_id=str(tool_context.workspace_root),
            tenant_id=str(getattr(principal, "tenant_id", "") or ""),
            principal_id=str(getattr(principal, "subject", "") or ""),
        )
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


async def ingest_user_images_for_turn(
    host: UserImageTurnHost,
    user_input: str,
    images: Sequence[ImageRef],
) -> None:
    error = await ingest_user_images(
        host.dependencies.media_memory,
        images,
        user_input=user_input,
        task_id=host.current_task_id,
        turn_id=host._current_turn_id,
        tool_context=host._turn_tool_context,
    )
    if error:
        await host._emit(ErrorOccurred(
            error, "media_memory.ingest_user_image"))


async def ingest_tool_media(
    service: MediaMemoryServicePort | None,
    tool_call: ToolCall,
    result: ToolResult,
    *,
    task_id: str,
    turn_id: str,
    tool_context: ToolContext,
) -> str:
    if service is None or not result.blocks:
        return ""
    principal = tool_context.principal
    try:
        await asyncio.to_thread(
            service.ingest_tool_result,
            result,
            tool_name=tool_call.name,
            task_id=task_id,
            turn_id=turn_id,
            tool_call_id=tool_call.id,
            session_id=tool_context.runtime.session_id or "",
            project_id=str(tool_context.workspace_root),
            tenant_id=str(getattr(principal, "tenant_id", "") or ""),
            principal_id=str(getattr(principal, "subject", "") or ""),
        )
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


__all__ = [
    "ingest_tool_media",
    "ingest_user_images",
    "ingest_user_images_for_turn",
]
