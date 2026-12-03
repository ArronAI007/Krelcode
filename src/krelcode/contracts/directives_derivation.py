"""Derivations over steering directives.

Split out of ``contracts.directives``: turning a user's steering text into a
``TaskDirective`` is a decision (which flags the directive implies), not a shape, so
it lives away from the directive DTOs.
"""

from __future__ import annotations

from krelcode.core.messages import ImageRef

from .directives import DirectiveKind, DirectivePriority, TaskDirective

__all__ = ["directive_from_text"]


def directive_from_text(
    text: str,
    *,
    task_id: str = "",
    session_id: str = "",
    images: tuple[ImageRef, ...] = (),
    kind: DirectiveKind | str = DirectiveKind.ADD_REQUIREMENT,
    priority: DirectivePriority | str = DirectivePriority.HIGH,
    sequence: int = 0,
) -> TaskDirective:
    normalized = " ".join(str(text or "").split())
    if not normalized:
        raise ValueError("Steering text 不能为空")
    resolved_kind = DirectiveKind(kind)
    requires_replan = resolved_kind in {
        DirectiveKind.NARROW_SCOPE,
        DirectiveKind.CHANGE_PRIORITY,
        DirectiveKind.STOP_ACTION,
        DirectiveKind.REPLACE_PLAN,
    }
    return TaskDirective(
        directive_id="",
        text=normalized,
        kind=resolved_kind,
        priority=priority,
        task_id=task_id,
        session_id=session_id,
        images=images,
        sequence=sequence,
        requires_replan=requires_replan,
        requires_reapproval=resolved_kind in {
            DirectiveKind.REPLACE_PLAN,
            DirectiveKind.STOP_ACTION,
        },
        affects_acceptance=resolved_kind in {
            DirectiveKind.NARROW_SCOPE,
            DirectiveKind.REPLACE_PLAN,
            DirectiveKind.PAUSE_TASK,
            DirectiveKind.CANCEL_TASK,
        },
    )
