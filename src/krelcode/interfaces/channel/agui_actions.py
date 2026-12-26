"""Server-issued A2UI action grants bound to one Thread and Task."""

from __future__ import annotations

from dataclasses import dataclass

from krelcode.contracts.a2ui import A2UIAction
from krelcode.contracts.channel import ChannelBinding
from krelcode.core.events import ApprovalRequested, ApprovalResolved, UserInputRequested, UserInputResolved
from krelcode.core.session_events import SessionEvent
from .agui_utils import safe_surface_id


@dataclass(frozen=True)
class A2UIActionGrant:
    thread_id: str
    task_id: str
    surface_id: str
    request_id: str
    kind: str
    components: frozenset[str]
    decisions: frozenset[str] = frozenset()


class A2UIActionGrantRegistry:
    def __init__(self) -> None:
        self._grants: dict[tuple[str, str], A2UIActionGrant] = {}

    def register(
        self,
        *,
        thread_id: str,
        task_id: str,
        event: SessionEvent,
    ) -> None:
        item = event.event
        grant: A2UIActionGrant | None = None
        if isinstance(item, ApprovalRequested):
            request_id = item.request_id or item.tool_call.id
            grant = A2UIActionGrant(
                thread_id=thread_id,
                task_id=event.task_id or task_id,
                surface_id=f"approval-{safe_surface_id(request_id)}",
                request_id=request_id,
                kind="approval",
                components=frozenset({"allow", "deny"}),
                decisions=frozenset({"allow", "deny"}),
            )
        elif isinstance(item, UserInputRequested):
            grant = A2UIActionGrant(
                thread_id=thread_id,
                task_id=event.task_id or task_id,
                surface_id=f"input-{safe_surface_id(item.request_id)}",
                request_id=item.request_id,
                kind="user_input",
                components=frozenset({"submit"}),
            )
        elif isinstance(item, ApprovalResolved):
            self._grants.pop((
                thread_id,
                f"approval-{safe_surface_id(item.request_id)}",
            ), None)
        elif isinstance(item, UserInputResolved):
            self._grants.pop((
                thread_id,
                f"input-{safe_surface_id(item.request_id)}",
            ), None)
        if grant is not None:
            self._grants[(grant.thread_id, grant.surface_id)] = grant

    def require(
        self,
        action: A2UIAction,
        binding: ChannelBinding,
    ) -> A2UIActionGrant:
        grant = self._grants.get(
            (action.thread_id, action.surface_id))
        if grant is None:
            raise PermissionError("A2UI action 没有对应的 Server Surface Grant")
        if binding.active_task_id != grant.task_id:
            raise PermissionError("A2UI action 与活动 Task 不匹配")
        if (
            action.user_id
            and binding.principal.principal_id != action.user_id
        ):
            raise PermissionError("A2UI action 用户身份与 Thread 不匹配")
        if action.source_component_id not in grant.components:
            raise PermissionError("A2UI action component 未获授权")
        kind = str(action.context.get("kind") or "").strip().lower()
        request_id = str(
            action.context.get("requestId")
            or action.context.get("request_id")
            or "").strip()
        if kind != grant.kind or request_id != grant.request_id:
            raise PermissionError("A2UI action request 未获授权")
        decision = str(action.context.get("decision") or "").strip()
        if grant.decisions and decision not in grant.decisions:
            raise PermissionError("A2UI approval decision 未获授权")
        return grant

    def consume(self, action: A2UIAction) -> None:
        self._grants.pop((action.thread_id, action.surface_id), None)

    def discard_task(self, task_id: str) -> None:
        self._grants = {
            key: grant
            for key, grant in self._grants.items()
            if grant.task_id != task_id
        }


__all__ = ["A2UIActionGrant", "A2UIActionGrantRegistry"]
