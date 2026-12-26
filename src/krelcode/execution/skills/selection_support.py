"""Synthetic selection outcomes for failures before evaluation completes."""

from __future__ import annotations

import asyncio
from typing import Callable, Optional

from krelcode.contracts.tool import ToolContext
from .manager import SkillManager
from .selection import (
    SkillAvailability,
    SkillSelectionDecision,
    SkillStage,
)
from .usage import SkillUsageAction, SkillUsageOutcome


def selection_failure_decision(
    manager: SkillManager,
    name: str,
    reason: str,
) -> SkillSelectionDecision:
    skill = manager.get(name)
    return SkillSelectionDecision(
        skill_name=name,
        version=skill.version if skill is not None else "",
        source=skill.source if skill is not None else "",
        stage=SkillStage.EXECUTION,
        availability=SkillAvailability.BLOCKED,
        reason=reason,
        manifest_hash=(
            skill.asset.content_digest
            if skill is not None and skill.asset is not None else ""),
    )


async def selection_with_usage_failure(
    manager: SkillManager,
    ctx: ToolContext,
    name: str,
    action: SkillUsageAction,
    selector: Callable[..., SkillSelectionDecision],
) -> tuple[Optional[SkillSelectionDecision], Optional[str]]:
    try:
        return await asyncio.to_thread(selector, manager, ctx, name), None
    except Exception as exc:
        decision = selection_failure_decision(manager, name, str(exc))
        await manager.record_usage_async(
            decision,
            action=action,
            outcome=SkillUsageOutcome.FAILURE,
            session_id=ctx.runtime.session_id or "",
            error_kind=type(exc).__name__,
        )
        return None, str(exc)


__all__ = ["selection_failure_decision", "selection_with_usage_failure"]
