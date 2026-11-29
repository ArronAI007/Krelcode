"""Typed runtime controls for steering directives and Action interrupts."""

from __future__ import annotations

import uuid
from typing import Any, Optional

from ...contracts.directives import (
    DirectiveKind,
    DirectivePriority,
    InterruptRequest,
    InterruptScope,
    TaskDirective,
    directive_from_text,
)
from ...core.events import (
    AgentEvent,
    DirectiveApplied,
    InterruptAcknowledged,
    InterruptRequested,
)
from ...core.messages import ImageRef, SteeringInput


def submit_task_directive(
    runtime: Any,
    message: str,
    *,
    images: Optional[list[ImageRef]] = None,
    kind: DirectiveKind | str = DirectiveKind.ADD_REQUIREMENT,
    priority: DirectivePriority | str = DirectivePriority.HIGH,
) -> str:
    """Queue one durable TaskDirective and journal its initial version."""
    text = message.strip()
    if not text:
        return ""
    task_id = runtime._query.task_id if runtime._query is not None else ""
    directive = directive_from_text(
        text,
        task_id=task_id,
        session_id=runtime._session_id,
        images=tuple(images or ()),
        kind=kind,
        priority=priority,
        sequence=_next_sequence(runtime, task_id),
    )
    runtime._turn.submit_steering(
        SteeringInput(text, tuple(images or ()), directive=directive))
    _record_directive(runtime, directive, task_id)
    return text if len(text) <= 40 else text[:40] + "…"


async def interrupt_action(
    runtime: Any,
    reason: str,
    *,
    operator: str = "",
    task_id: str = "",
    force: bool = False,
) -> InterruptRequest:
    """Stop one Action while preserving the owning Task."""
    resolved_task_id = task_id or (
        runtime._query.task_id if runtime._query is not None else "")
    if not resolved_task_id:
        raise RuntimeError("没有可中断的活动 Task")
    request = InterruptRequest(
        request_id=f"interrupt-{uuid.uuid4().hex[:16]}",
        task_id=resolved_task_id,
        reason=reason,
        scope=InterruptScope.ACTION,
        action_id=runtime.current_action_id,
        operator=operator,
        force=force,
    )
    _record_interrupt(runtime, request, "interrupt_requested")
    await runtime.bus.emit(InterruptRequested(
        request_id=request.request_id,
        scope=InterruptScope(request.scope).value,
        task_id=request.task_id,
        action_id=request.action_id,
        reason=request.reason,
        operator=request.operator,
        force=request.force,
    ))
    runtime._turn.interrupt_current_action(request.reason)
    _record_interrupt(runtime, request, "interrupt_acknowledged")
    await runtime.bus.emit(InterruptAcknowledged(
        request_id=request.request_id,
        scope=InterruptScope(request.scope).value,
        task_id=request.task_id,
        action_id=request.action_id,
        task_preserved=True,
    ))
    return request


def record_directive_event(
    runtime: Any,
    event: AgentEvent,
) -> None:
    if runtime.task_runtime is None or runtime._query is None:
        return
    if not isinstance(event, DirectiveApplied):
        return
    runtime.task_runtime.record_event(
        runtime._query.task_id,
        {"application": {
            "directive_id": event.directive_id,
            "kind": event.kind,
            "status": event.status,
            "plan_revision_id": event.plan_revision_id,
            "requires_reapproval": event.requires_reapproval,
            "evidence": dict(event.evidence),
        }},
        event_type="directive_applied",
    )


def _next_sequence(runtime: Any, task_id: str) -> int:
    cursor = 0
    if task_id and runtime.task_runtime is not None:
        try:
            cursor = runtime.task_runtime.inspect(
                task_id).event_cursor.sequence
        except KeyError:
            cursor = 0
    sequence = max(int(runtime._directive_sequence), int(cursor)) + 1
    runtime._directive_sequence = sequence
    return sequence


def _record_directive(
    runtime: Any,
    directive: TaskDirective,
    task_id: str,
) -> None:
    if not task_id or runtime.task_runtime is None:
        return
    runtime.task_runtime.record_event(
        task_id,
        {"directive": directive.to_dict()},
        event_type="task_directive",
    )


def _record_interrupt(
    runtime: Any,
    request: InterruptRequest,
    event_type: str,
) -> None:
    if runtime.task_runtime is None:
        return
    try:
        runtime.task_runtime.record_event(
            request.task_id,
            {"interrupt": request.to_dict()},
            event_type=event_type,
        )
    except KeyError:
        pass


__all__ = [
    "interrupt_action",
    "record_directive_event",
    "submit_task_directive",
]
