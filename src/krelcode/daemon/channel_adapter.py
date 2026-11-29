"""Channel task port backed by the Krelcode daemon task RPC."""

from __future__ import annotations

from typing import Awaitable, Callable, Mapping, Optional, Sequence

from ..contracts.application import ApplicationRequest
from ..contracts.channel import (
    ChannelBinding,
    ChannelControlAction,
    ChannelInputEvent,
    ChannelTaskPort,
)
from .client_tasks import DaemonTaskClient

ApprovalResolver = Callable[[str, str, str], Awaitable[bool]]
UserInputResolver = Callable[
    [str, str, str, str],
    Awaitable[bool],
]


class DaemonChannelTaskPort(ChannelTaskPort):
    """Use daemon RPC for connection-independent task execution."""

    def __init__(
        self,
        client: DaemonTaskClient,
        *,
        approval_resolver: Optional[ApprovalResolver] = None,
        user_input_resolver: Optional[UserInputResolver] = None,
    ) -> None:
        self.client = client
        self.approval_resolver = approval_resolver
        self.user_input_resolver = user_input_resolver

    async def submit(
        self,
        request: ApplicationRequest,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> tuple[str, str]:
        result = await self.client.submit(
            request.goal,
            application=request,
            task_id=str(event.metadata.get("task_id") or ""),
            parent_task_id=str(event.metadata.get("parent_task_id") or ""),
            idempotency_key=event.idempotency_key or event.event_id,
        )
        task_id = str(result.get("task_id") or "")
        if not task_id:
            raise RuntimeError("Daemon task.submit 未返回 task_id")
        return task_id, binding.session_id

    async def steer(
        self,
        task_id: str,
        text: str,
        *,
        images: Sequence[object] = (),
    ) -> None:
        if not await self.client.steer(task_id, text):
            raise RuntimeError(f"Daemon task.steer 未接受任务: {task_id}")

    async def control(
        self,
        task_id: str,
        action: ChannelControlAction | str,
    ) -> bool:
        resolved = ChannelControlAction(action)
        if resolved is ChannelControlAction.PAUSE:
            return await self.client.pause(task_id)
        if resolved is ChannelControlAction.RESUME:
            return await self.client.resume(task_id)
        if resolved is ChannelControlAction.CANCEL:
            return await self.client.cancel(task_id)
        if resolved is ChannelControlAction.INTERRUPT_ACTION:
            # Daemon exposes task-level cancel; action-only interrupt requires
            # an active object-capability route and is fail-closed here.
            return False
        return False

    async def resolve_approval(
        self,
        task_id: str,
        request_id: str,
        decision: str,
    ) -> bool:
        resolved = await self.client.resolve_approval(
            task_id, request_id, decision)
        if resolved:
            return True
        if self.approval_resolver is None:
            return False
        return await self.approval_resolver(task_id, request_id, decision)

    async def resolve_user_input(
        self,
        task_id: str,
        request_id: str,
        content: str,
        *,
        action: str = "submit",
    ) -> bool:
        resolved = await self.client.resolve_user_input(
            task_id,
            request_id,
            content,
            action=action,
        )
        if resolved:
            return True
        if self.user_input_resolver is None:
            return False
        return await self.user_input_resolver(
            task_id, request_id, content, action)

    async def events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]:
        return await self.client.events(
            task_id,
            after_sequence=after_sequence,
            limit=limit,
        )

    async def inspect(self, task_id: str) -> Mapping[str, object]:
        return await self.client.inspect(task_id)


__all__ = ["DaemonChannelTaskPort"]
