"""Typed runtime controls for steering directives and Action interrupts."""

from __future__ import annotations

import time

import asyncio
import uuid
from typing import Any, Optional

from ....contracts.directives import (
    DirectiveKind,
    DirectivePriority,
    InterruptRequest,
    InterruptScope,
    TaskDirective,
)
from ....contracts.directives_derivation import directive_from_text
from ....core.events import DirectiveApplied, InterruptAcknowledged, InterruptRequested
from krelcode.core.events import AgentEvent
from ....core.messages import ImageRef, SteeringInput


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
    resolved_kind = DirectiveKind(directive.kind)
    if resolved_kind not in {
        DirectiveKind.PAUSE_TASK,
        DirectiveKind.CANCEL_TASK,
    }:
        runtime._turn.submit_steering(
            SteeringInput(text, tuple(images or ()), directive=directive))
        _register_steering(runtime, text, images, directive)
    _record_directive(runtime, directive, task_id)
    if resolved_kind in {
        DirectiveKind.STOP_ACTION,
        DirectiveKind.PAUSE_TASK,
        DirectiveKind.CANCEL_TASK,
    }:
        _dispatch_control(runtime, directive, task_id)
    return text if len(text) <= 40 else text[:40] + "…"


def _resolve_action_target(runtime: Any, explicit: str) -> str:
    """确定被中断的 action：显式优先；多个在飞时拒绝（不猜）。"""
    if explicit:
        return explicit
    candidates = tuple(
        str(item) for item in (getattr(runtime, "active_action_ids", ()) or ()))
    if len(candidates) > 1:
        raise ValueError(
            "当前有多个动作在飞，中断目标不唯一: "
            + ", ".join(candidates[:5])
            + "；请显式指定 action_id")
    if candidates:
        return candidates[0]
    return str(getattr(runtime, "current_action_id", "") or "")


async def interrupt_action(
    runtime: Any,
    reason: str = "用户中断当前 Action",
    *,
    operator: str = "",
    task_id: str = "",
    force: bool = False,
    action_id: str = "",
) -> InterruptRequest:
    """Stop one Action while preserving the owning Task.

    并行只读调用同时在飞时，"当前 action"是有歧义的（共享投影只记得最后
    开始的那一个）。此时必须显式给 ``action_id``，否则拒绝而不是猜错目标。
    """
    resolved_task_id = task_id or (
        runtime._query.task_id if runtime._query is not None else "")
    if not resolved_task_id:
        raise RuntimeError("没有可中断的活动 Task")
    resolved_action_id = _resolve_action_target(runtime, action_id)
    request = InterruptRequest(
        request_id=f"interrupt-{uuid.uuid4().hex[:16]}",
        task_id=resolved_task_id,
        reason=reason,
        scope=InterruptScope.ACTION,
        action_id=resolved_action_id,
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


def _register_steering(
    runtime: Any,
    text: str,
    images: Any,
    directive: Any,
) -> None:
    """登记这一条 steering 的意图与入队时间（inbox 是唯一去向记录处）。"""
    turn = getattr(runtime, "_turn", None)
    services = getattr(turn, "services", None)
    session = getattr(services, "session", None)
    inbox = getattr(session, "input_inbox", None)
    enqueue = getattr(inbox, "enqueue", None)
    if not callable(enqueue):
        return
    enqueue(
        "steering",
        text=text,
        images=tuple(images or ()),
        directive=directive,
        enqueued_at=time.time(),
    )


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


def _dispatch_control(
    runtime: Any,
    directive: TaskDirective,
    task_id: str,
) -> None:
    _record_control(runtime, directive, task_id, "scheduled")
    try:
        task = asyncio.get_running_loop().create_task(
            _run_control(runtime, directive, task_id))
    except RuntimeError as exc:
        _record_control(
            runtime,
            directive,
            task_id,
            "failed",
            error=str(exc),
        )
        return
    control_tasks = getattr(runtime, "_control_tasks", None)
    if isinstance(control_tasks, set):
        control_tasks.add(task)
        task.add_done_callback(control_tasks.discard)


async def _run_control(
    runtime: Any,
    directive: TaskDirective,
    task_id: str,
) -> None:
    kind = DirectiveKind(directive.kind)
    try:
        if kind is DirectiveKind.STOP_ACTION:
            request = await runtime.interrupt_current_action(
                directive.text,
                operator=directive.source,
                task_id=task_id,
            )
            result: object = request.to_dict()
        elif kind is DirectiveKind.PAUSE_TASK:
            result = bool(await runtime.pause_task(task_id))
        else:
            result = bool(await runtime.cancel_task(task_id))
        _record_control(
            runtime,
            directive,
            task_id,
            "completed",
            result=result,
        )
    except Exception as exc:
        _record_control(
            runtime,
            directive,
            task_id,
            "failed",
            error=f"{type(exc).__name__}: {exc}",
        )


def _record_control(
    runtime: Any,
    directive: TaskDirective,
    task_id: str,
    status: str,
    *,
    result: object = None,
    error: str = "",
) -> None:
    if runtime.task_runtime is None or not task_id:
        return
    try:
        runtime.task_runtime.record_event(
            task_id,
            {"control": {
                "directive_id": directive.directive_id,
                "kind": DirectiveKind(directive.kind).value,
                "status": status,
                "result": result,
                "error": error,
            }},
            event_type=f"task_control_{status}",
        )
    except KeyError:
        pass
    if status == "completed":
        try:
            runtime.task_runtime.record_event(
                task_id,
                {"application": {
                    "directive_id": directive.directive_id,
                    "kind": DirectiveKind(directive.kind).value,
                    "status": "applied",
                    "requires_reapproval": directive.requires_reapproval,
                    "evidence": {
                        "control_status": status,
                        "control_result": result,
                        "control_error": error,
                    },
                }},
                event_type="directive_applied",
            )
        except KeyError:
            pass


__all__ = [
    "interrupt_action",
    "record_directive_event",
    "submit_task_directive",
]
