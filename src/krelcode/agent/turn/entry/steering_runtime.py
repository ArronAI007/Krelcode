"""Apply durable TaskDirectives to plan and working context."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, Mapping, Optional, Protocol

from ....contracts.directives import (
    DirectiveApplication,
    DirectiveKind,
    DirectivePriority,
    DirectiveStatus,
    TaskDirective,
)
from ....contracts.tool import ToolContext
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.contracts.plan import PlanApprovalStatus, PlanNode, PlanNodeStatus
from krelcode.contracts.plan_control import PlanControl
from ....core.messages import ImageRef, Message, SteeringInput
from ....core.events import DirectiveApplied, UserSteered
from ..replay.observation import steering_observation

STEERING_PREFIX = "[用户插话] "


class _SteeringHost(Protocol):
    _turn_tool_context: ToolContext
    working_context_store: object


def project_recovery_directives(
    continuation: TaskContinuation,
) -> TaskContinuation:
    """Apply pending steering to the authoritative pre-restore task state."""
    control = (
        PlanControl.from_mapping(continuation.plan)
        if continuation.plan else None
    )
    records: list[Mapping[str, object]] = []
    projected_ids: list[str] = []
    unresolved_control_ids: list[str] = []
    directives = [
        TaskDirective.from_mapping(raw)
        for raw in continuation.directives
    ]
    directives.sort(key=lambda item: (
        -_priority_rank(item.priority),
        item.sequence,
        item.created_at,
    ))
    for directive in directives:
        record = directive.to_dict()
        if directive.status is not DirectiveStatus.PENDING:
            records.append(record)
            continue
        kind = DirectiveKind(directive.kind)
        if kind in {DirectiveKind.PAUSE_TASK, DirectiveKind.CANCEL_TASK}:
            unresolved_control_ids.append(directive.directive_id)
            records.append(record)
            continue
        revised = _revise_plan(control, directive)
        if revised is not None:
            control = revised
        application = DirectiveApplication(
            directive_id=directive.directive_id,
            status=DirectiveStatus.APPLIED,
            plan_revision_id=(
                control.revision.revision_id if control is not None else ""),
            requires_reapproval=directive.requires_reapproval,
            evidence={
                "recovered_before_context_restore": True,
                "kind": kind.value,
                "priority": DirectivePriority(directive.priority).value,
                "target_plan_node_ids": list(
                    directive.target_plan_node_ids),
            },
        )
        record["status"] = DirectiveStatus.APPLIED.value
        record["application"] = application.to_dict()
        records.append(record)
        projected_ids.append(directive.directive_id)
    metadata = dict(continuation.metadata)
    metadata["recovery_projected_directive_ids"] = projected_ids
    metadata["recovery_unresolved_control_ids"] = unresolved_control_ids
    return replace(
        continuation,
        plan=control.as_dict() if control is not None else continuation.plan,
        directives=tuple(records),
        metadata=metadata,
    )


def apply_task_directive(
    host: _SteeringHost,
    directive: TaskDirective,
) -> tuple[PlanControl | None, DirectiveApplication]:
    turn_context = host._turn_tool_context
    control = getattr(turn_context, "plan_control", None)
    revised = _revise_plan(control, directive)
    if revised is not None:
        host._turn_tool_context = replace(
            turn_context,
            plan_control=revised,
            plan_control_mode=revised.mode,
        )
        _record_plan(host, revised, directive)
    _record_directive(host, directive, revised)
    return revised, DirectiveApplication(
        directive_id=directive.directive_id,
        status=DirectiveStatus.APPLIED,
        plan_revision_id=(
            revised.revision.revision_id if revised is not None else ""),
        requires_reapproval=directive.requires_reapproval,
        evidence={
            "kind": DirectiveKind(directive.kind).value,
            "priority": DirectivePriority(directive.priority).value,
            "target_plan_node_ids": list(directive.target_plan_node_ids),
        },
    )


async def consume_steering_queue(host: Any) -> None:
    """Consume queued steering only at a loop safe point."""
    while not host.steering_queue.empty():
        try:
            item = host.steering_queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        text = ""
        images: list[ImageRef] = []
        directive: Optional[TaskDirective] = None
        if isinstance(item, SteeringInput):
            text = item.text.strip()
            images = list(item.images)
            raw_directive = item.directive
            if isinstance(raw_directive, TaskDirective):
                directive = raw_directive
            elif isinstance(raw_directive, dict):
                directive = TaskDirective.from_mapping(raw_directive)
        else:
            text = str(item).strip()
        if not text:
            continue
        if directive is not None:
            _, application = apply_task_directive(host, directive)
            await host._emit(DirectiveApplied(
                directive_id=application.directive_id,
                kind=DirectiveKind(directive.kind).value,
                status=DirectiveStatus(application.status).value,
                plan_revision_id=application.plan_revision_id,
                requires_reapproval=application.requires_reapproval,
                evidence=dict(application.evidence),
            ))
        if host.history and host.history[-1].role == "user":
            last = host.history[-1]
            last.content = (
                (last.content or "") + "\n" + STEERING_PREFIX + text)
            if images:
                last.images = list(last.images or []) + images
        else:
            host.history.append(
                Message.user(STEERING_PREFIX + text, images=images or None))
        _mark_merged(host)
        await host._emit(UserSteered(text))
        await host._record_observation(steering_observation(
            turn_id=host._current_turn_id,
            text=text,
        ))


def _mark_merged(host: Any) -> None:
    """合并成功那一刻写 ``MERGED_IN_TURN``（唯一真相，R6）。

    inbox 不在（单测/嵌入方直接构造 AgentLoop）时是 no-op，不影响既有行为。
    """
    services = getattr(host, "services", None)
    session = getattr(services, "session", None)
    inbox = getattr(session, "input_inbox", None)
    mark = getattr(inbox, "mark_next_merged", None)
    if callable(mark):
        mark()


def _revise_plan(
    control: object,
    directive: TaskDirective,
) -> Optional[PlanControl]:
    if not isinstance(control, PlanControl) or not control.nodes:
        return None
    if not directive.requires_replan and directive.kind not in {
        DirectiveKind.STOP_ACTION,
        DirectiveKind.REPLACE_PLAN,
    }:
        return None
    target_ids = set(directive.target_plan_node_ids)
    replacement = (
        DirectiveKind(directive.kind) is DirectiveKind.REPLACE_PLAN)
    nodes = tuple(
        replace(node, status=PlanNodeStatus.CANCELLED)
        if (
            node.status is not PlanNodeStatus.COMPLETED
            and (
                node.id in target_ids
                or replacement
            )
        )
        else node
        for node in control.nodes
    )
    return control.revise(
        nodes,
        mode=control.mode,
        approval=(
            PlanApprovalStatus.PENDING
            if directive.requires_reapproval
            else control.approval
        ),
        trigger_observation_id=directive.directive_id,
        trigger_fact=f"steering:{directive.directive_id}:{directive.text[:160]}",
    )


def _priority_rank(priority: DirectivePriority | str) -> int:
    return {
        DirectivePriority.URGENT: 3,
        DirectivePriority.HIGH: 2,
        DirectivePriority.NORMAL: 1,
    }[DirectivePriority(priority)]


def _record_plan(
    host: _SteeringHost,
    control: PlanControl,
    directive: TaskDirective,
) -> None:
    store = host.working_context_store
    recorder = getattr(store, "record_plan", None)
    if not callable(recorder):
        return
    recorder(
        tuple(node.objective for node in control.nodes),
        tuple(PlanNodeStatus(node.status).value for node in control.nodes),
        active_index=-1,
        explanation=f"steering:{directive.directive_id}",
    )


def _record_directive(
    host: _SteeringHost,
    directive: TaskDirective,
    control: Optional[PlanControl],
) -> None:
    store = host.working_context_store
    upsert = getattr(store, "upsert", None)
    if not callable(upsert):
        return
    recorded = replace(directive, status=DirectiveStatus.APPLIED)
    upsert(
        "task_directive",
        recorded.text,
        id=recorded.directive_id,
        source="user_steering",
        status="active",
        metadata={
            "directive": recorded.to_dict(),
            "plan_revision_id": (
                control.revision.revision_id if control is not None else ""),
            "requires_reapproval": directive.requires_reapproval,
        },
    )


__all__ = [
    "apply_task_directive",
    "consume_steering_queue",
    "project_recovery_directives",
]
