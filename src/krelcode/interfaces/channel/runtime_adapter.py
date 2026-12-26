"""Channel task port backed by one local AgentRuntime."""

from __future__ import annotations

from typing import Awaitable, Callable, Optional, Sequence

from krelcode.decision.agent.turn.entry.query_session import QuerySession
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.contracts.channel import ChannelBinding, ChannelControlAction, ChannelInputEvent, ChannelTaskPort
from krelcode.contracts.application import ApplicationRequest
from krelcode.core.messages import ImageRef

ApprovalResolver = Callable[[str, str, str], Awaitable[bool]]
UserInputResolver = Callable[
    [str, str, str, str],
    Awaitable[bool],
]


class AgentRuntimeChannelTaskPort(ChannelTaskPort):
    """Expose the local AgentRuntime through the Channel task boundary."""

    def __init__(
        self,
        runtime: AgentRuntime,
        *,
        approval_resolver: Optional[ApprovalResolver] = None,
        user_input_resolver: Optional[UserInputResolver] = None,
    ) -> None:
        self.runtime = runtime
        self.approval_resolver = approval_resolver
        self.user_input_resolver = user_input_resolver
        self._queries: dict[str, QuerySession] = {}

    async def submit(
        self,
        request: ApplicationRequest,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> tuple[str, str]:
        images = [
            ImageRef(
                media_type=item.media_type,
                data_b64=item.content_ref,
                source_path=item.name or None,
            )
            for item in event.attachments
            if item.media_type.startswith("image/") and item.content_ref
        ]
        starter = getattr(
            self.runtime, "start_query_with_environment", None)
        query = (
            await starter(
                request.goal,
                images=images or None,
                application_request=request,
                task_id=str(event.metadata.get("task_id") or ""),
                session_id=binding.session_id,
                idempotency_key=event.idempotency_key or event.event_id,
            )
            if callable(starter)
            else self.runtime.start_query(
                request.goal,
                images=images or None,
                application_request=request,
                task_id=str(event.metadata.get("task_id") or ""),
                session_id=binding.session_id,
                idempotency_key=event.idempotency_key or event.event_id,
            )
        )
        self._queries[query.task_id] = query
        return query.task_id, binding.session_id

    async def steer(
        self,
        task_id: str,
        text: str,
        *,
        images: Sequence[object] = (),
    ) -> None:
        active = self._active_query(task_id)
        if active is None:
            raise KeyError(f"未知或非活动 Channel task: {task_id}")
        self.runtime.steer(text)

    async def control(
        self,
        task_id: str,
        action: ChannelControlAction | str,
    ) -> bool:
        resolved = ChannelControlAction(action)
        if resolved is ChannelControlAction.INTERRUPT_ACTION:
            if not self.runtime.is_running:
                return False
            await self.runtime.interrupt_current_action(
                "Channel requested action interrupt")
            return True
        if resolved is ChannelControlAction.PAUSE:
            return await self.runtime.pause_task(task_id)
        if resolved is ChannelControlAction.RESUME:
            return await self.runtime.resume_task(task_id)
        if resolved is ChannelControlAction.CANCEL:
            return await self.runtime.cancel_task(task_id)
        return False

    async def resolve_approval(
        self,
        task_id: str,
        request_id: str,
        decision: str,
    ) -> bool:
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
        if self.user_input_resolver is None:
            return False
        return await self.user_input_resolver(
            task_id, request_id, content, action)

    def query(self, task_id: str) -> Optional[QuerySession]:
        return self._queries.get(task_id)

    def _active_query(self, task_id: str) -> Optional[QuerySession]:
        query = self._queries.get(task_id)
        if query is None or query.done:
            return None
        return query


__all__ = ["AgentRuntimeChannelTaskPort"]
