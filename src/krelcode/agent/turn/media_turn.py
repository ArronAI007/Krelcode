"""Non-blocking media-memory side effects for turn and tool boundaries."""

from __future__ import annotations

import asyncio
from typing import Sequence

from krelcode.contracts.tool import ToolResult
from krelcode.core.messages import ImageRef, ToolCall
from krelcode.contracts.tool import ToolContext

from .runtime_services import MediaMemoryServicePort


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


__all__ = ["ingest_tool_media", "ingest_user_images"]
