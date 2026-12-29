"""Stable recovery actions projected from durable task facts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Sequence

from krelcode.contracts.task_lifecycle import TaskRecoveryDecision
from krelcode.contracts.side_effects import SideEffectCommitPhase, SideEffectStatus, SideEffectSubmissionCertainty, TaskSideEffectRecord


class TaskRecoveryAction(str, Enum):
    """Stable recovery action projected to clients and operators."""

    CONTINUE = "continue"
    REUSE_COMPLETED = "reuse_completed"
    WAIT = "wait"
    RESUME = "resume"
    START_UNEXECUTED = "start_unexecuted"
    VERIFY_EXTERNAL_STATE = "verify_external_state"
    REQUEST_USER = "request_user"
    COMPENSATE = "compensate"
    FAIL = "fail"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class SideEffectRecoveryProjection:
    """Client-safe recovery decision for one recorded side effect."""

    effect_id: str
    status: SideEffectStatus | str
    action: TaskRecoveryAction | str
    reason: str = ""
    queryable: bool = False
    retry_safe: bool = False
    requires_user: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "effect_id", str(self.effect_id or "").strip())
        object.__setattr__(
            self, "status", SideEffectStatus(self.status))
        object.__setattr__(
            self, "action", TaskRecoveryAction(self.action))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(self, "queryable", bool(self.queryable))
        object.__setattr__(self, "retry_safe", bool(self.retry_safe))
        object.__setattr__(
            self, "requires_user", bool(self.requires_user))

    def to_dict(self) -> dict[str, object]:
        return {
            "effect_id": self.effect_id,
            "status": SideEffectStatus(self.status).value,
            "action": TaskRecoveryAction(self.action).value,
            "reason": self.reason,
            "queryable": self.queryable,
            "retry_safe": self.retry_safe,
            "requires_user": self.requires_user,
        }


@dataclass(frozen=True)
class TaskRecoveryProjection:
    """One stable recovery recommendation shared by all client surfaces."""

    task_id: str
    status: str
    action: TaskRecoveryAction | str
    reason: str = ""
    requires_user: bool = False
    retry_safe: bool = False
    side_effects: tuple[SideEffectRecoveryProjection, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(self, "status", str(self.status or "").strip())
        object.__setattr__(
            self, "action", TaskRecoveryAction(self.action))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self, "requires_user", bool(self.requires_user))
        object.__setattr__(self, "retry_safe", bool(self.retry_safe))
        object.__setattr__(self, "side_effects", tuple(self.side_effects))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "action": TaskRecoveryAction(self.action).value,
            "reason": self.reason,
            "requires_user": self.requires_user,
            "retry_safe": self.retry_safe,
            "side_effects": [
                item.to_dict() for item in self.side_effects
            ],
            "metadata": dict(self.metadata),
        }


def decide_side_effect_recovery(
    effect: TaskSideEffectRecord,
) -> SideEffectRecoveryProjection:
    """Map durable effect evidence to one fail-closed recovery action."""
    status = SideEffectStatus(effect.status)
    queryable = bool(
        effect.external_system
        and effect.external_object_id
        and effect.authoritative_query
    )
    if status is SideEffectStatus.COMMITTED:
        return SideEffectRecoveryProjection(
            effect_id=effect.effect_id,
            status=status,
            action=TaskRecoveryAction.REUSE_COMPLETED,
            reason="side effect is committed; reuse the recorded result",
        )
    if status is SideEffectStatus.COMPENSATED:
        return SideEffectRecoveryProjection(
            effect_id=effect.effect_id,
            status=status,
            action=TaskRecoveryAction.REUSE_COMPLETED,
            reason="side effect was compensated; do not replay it",
        )
    if status is SideEffectStatus.NOT_APPLIED:
        return SideEffectRecoveryProjection(
            effect_id=effect.effect_id,
            status=status,
            action=TaskRecoveryAction.START_UNEXECUTED,
            reason="side effect is known not to have been applied",
            retry_safe=True,
        )
    if (
        status is SideEffectStatus.PENDING
        and effect.submission_certainty
        is SideEffectSubmissionCertainty.NOT_SUBMITTED
        and SideEffectCommitPhase(effect.commit_phase) in {
            SideEffectCommitPhase.PREPARED,
            SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
        }
    ):
        return SideEffectRecoveryProjection(
            effect_id=effect.effect_id,
            status=status,
            action=TaskRecoveryAction.START_UNEXECUTED,
            reason=(
                "submission was not started; the operation can be "
                "started from the durable intent"),
            retry_safe=True,
        )
    if status in {
        SideEffectStatus.PENDING,
        SideEffectStatus.UNKNOWN,
    }:
        external_state = str(
            effect.authoritative_result.get("state") or "")
        if external_state in {"queued", "running"}:
            return SideEffectRecoveryProjection(
                effect_id=effect.effect_id,
                status=status,
                action=TaskRecoveryAction.WAIT,
                reason=(
                    "authoritative external operation is "
                    f"{external_state}"
                ),
                queryable=queryable,
            )
        if queryable:
            return SideEffectRecoveryProjection(
                effect_id=effect.effect_id,
                status=status,
                action=TaskRecoveryAction.VERIFY_EXTERNAL_STATE,
                reason=(
                    "submission certainty is unresolved; query the "
                    "authoritative external object before replay"
                ),
                queryable=True,
            )
        return SideEffectRecoveryProjection(
            effect_id=effect.effect_id,
            status=status,
            action=TaskRecoveryAction.REQUEST_USER,
            reason=(
                "side effect is unresolved and lacks a stable external "
                "object identity plus authoritative query"
            ),
            requires_user=True,
        )
    return SideEffectRecoveryProjection(
        effect_id=effect.effect_id,
        status=status,
        action=TaskRecoveryAction.COMPENSATE,
        reason="side-effect compensation failed and needs manual resolution",
        requires_user=True,
    )


def project_task_recovery(
    *,
    task_id: str,
    status: str,
    side_effects: Sequence[TaskSideEffectRecord] = (),
    recovery_decision: Optional[TaskRecoveryDecision] = None,
    wait_kind: str = "",
) -> TaskRecoveryProjection:
    """Project internal recovery facts to a stable client-facing action."""
    resolved_status = str(status or "").strip().lower()
    effect_projections = tuple(
        decide_side_effect_recovery(effect)
        for effect in side_effects
    )
    unresolved = tuple(
        item for item in effect_projections
        if item.action not in {
            TaskRecoveryAction.REUSE_COMPLETED,
            TaskRecoveryAction.START_UNEXECUTED,
        }
    )
    if recovery_decision is not None and not recovery_decision.allowed:
        failed = recovery_decision.failed_checks
        codes = tuple(item.code for item in failed)
        reasons = "; ".join(
            item.reason for item in failed if item.reason)
        if (
            "side_effects.external_pending" in codes
            and unresolved
            and all(
                item.action is TaskRecoveryAction.WAIT
                for item in unresolved)
        ):
            action = TaskRecoveryAction.WAIT
        elif any(code.startswith("side_effects") for code in codes):
            queryable = bool(unresolved) and all(
                item.queryable for item in unresolved)
            action = (
                TaskRecoveryAction.VERIFY_EXTERNAL_STATE
                if queryable else TaskRecoveryAction.REQUEST_USER
            )
        elif any("storage" in code for code in codes):
            action = TaskRecoveryAction.WAIT
        elif any(
            token in code
            for code in codes
            for token in ("wait", "approval", "budget")
        ):
            action = TaskRecoveryAction.WAIT
        else:
            action = TaskRecoveryAction.REQUEST_USER
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=action,
            reason=reasons or "recovery preflight blocked continuation",
            requires_user=(
                recovery_decision.requires_user
                or action is TaskRecoveryAction.REQUEST_USER
            ),
            retry_safe=False,
            side_effects=effect_projections,
            metadata={
                "wait_kind": wait_kind,
                "failed_checks": list(codes),
            },
        )
    if resolved_status == "completed":
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=TaskRecoveryAction.REUSE_COMPLETED,
            reason="task is completed; reuse its committed result",
            side_effects=effect_projections,
        )
    if resolved_status == "cancelled":
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=TaskRecoveryAction.CANCELLED,
            reason="task was cancelled",
            side_effects=effect_projections,
        )
    if resolved_status in {"failed", "timed_out"}:
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=TaskRecoveryAction.FAIL,
            reason="task reached a terminal failure state",
            side_effects=effect_projections,
        )
    if unresolved:
        verify = tuple(
            item for item in unresolved
            if item.action is TaskRecoveryAction.VERIFY_EXTERNAL_STATE
        )
        waiting = tuple(
            item for item in unresolved
            if item.action is TaskRecoveryAction.WAIT
        )
        manual = tuple(
            item for item in unresolved
            if item.action in {
                TaskRecoveryAction.REQUEST_USER,
                TaskRecoveryAction.COMPENSATE,
            }
        )
        if verify and not manual:
            return TaskRecoveryProjection(
                task_id=task_id,
                status=resolved_status,
                action=TaskRecoveryAction.VERIFY_EXTERNAL_STATE,
                reason=(
                    "query authoritative external state before continuing"),
                side_effects=effect_projections,
            )
        if waiting and not manual and not verify:
            return TaskRecoveryProjection(
                task_id=task_id,
                status=resolved_status,
                action=TaskRecoveryAction.WAIT,
                reason="authoritative external operation is still running",
                side_effects=effect_projections,
            )
        action = (
            TaskRecoveryAction.COMPENSATE
            if manual and all(
                item.action is TaskRecoveryAction.COMPENSATE
                for item in manual)
            else TaskRecoveryAction.REQUEST_USER
        )
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=action,
            reason=(
                "external effect compensation must be resolved"
                if action is TaskRecoveryAction.COMPENSATE
                else "at least one external effect cannot be proven safe"
            ),
            requires_user=True,
            side_effects=effect_projections,
        )
    if resolved_status == "waiting":
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=TaskRecoveryAction.WAIT,
            reason="task is waiting for a durable condition",
            side_effects=effect_projections,
            metadata={"wait_kind": wait_kind},
        )
    if resolved_status in {
        "paused",
        "interrupted",
        "waiting_storage",
    }:
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=(
                TaskRecoveryAction.WAIT
                if resolved_status == "waiting_storage"
                else TaskRecoveryAction.RESUME
            ),
            reason=(
                "storage is unavailable; wait for the durable state store"
                if resolved_status == "waiting_storage"
                else "task can resume from its committed checkpoint"
            ),
            retry_safe=resolved_status != "waiting_storage",
            side_effects=effect_projections,
        )
    if resolved_status in {"queued", "running", "retrying", "cancelling"}:
        return TaskRecoveryProjection(
            task_id=task_id,
            status=resolved_status,
            action=TaskRecoveryAction.CONTINUE,
            reason="task is already owned by an active execution",
            side_effects=effect_projections,
        )
    return TaskRecoveryProjection(
        task_id=task_id,
        status=resolved_status,
        action=TaskRecoveryAction.REQUEST_USER,
        reason="task status has no automatic recovery rule",
        requires_user=True,
        side_effects=effect_projections,
    )




@dataclass(frozen=True)
class CompensationDecision:
    """One side effect's compensation step in reverse commit order."""

    effect_id: str
    action: TaskRecoveryAction | str
    tool_name: str = ""
    arguments: Mapping[str, object] = field(default_factory=dict)
    reason: str = ""
    requires_user: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "effect_id", str(self.effect_id or ""))
        object.__setattr__(self, "action", TaskRecoveryAction(self.action))
        object.__setattr__(
            self, "tool_name", str(self.tool_name or "").strip())
        object.__setattr__(
            self, "arguments", MappingProxyType(dict(self.arguments)))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self, "requires_user", bool(self.requires_user))

    def to_dict(self) -> dict[str, object]:
        return {
            "effect_id": self.effect_id,
            "action": TaskRecoveryAction(self.action).value,
            "tool_name": self.tool_name,
            "arguments": dict(self.arguments),
            "reason": self.reason,
            "requires_user": self.requires_user,
        }


def plan_compensation_transaction(
    side_effects: Sequence[TaskSideEffectRecord],
) -> tuple[CompensationDecision, ...]:
    """Build a reverse-order, fail-closed compensation plan.

    Only COMMITTED effects that explicitly opt into ``auto_compensate`` and
    declare an executable ``compensation_tool`` are auto-run. UNKNOWN/PENDING
    effects require verification/user resolution and are never replayed.
    """
    decisions: list[CompensationDecision] = []
    for effect in reversed(tuple(side_effects)):
        status = SideEffectStatus(effect.status)
        metadata = effect.metadata
        if status is SideEffectStatus.COMMITTED:
            auto = bool(metadata.get("auto_compensate", False))
            tool_name = str(metadata.get("compensation_tool") or "")
            raw_arguments = metadata.get("compensation_arguments")
            arguments = (
                dict(raw_arguments)
                if isinstance(raw_arguments, Mapping) else {}
            )
            if auto and tool_name:
                decisions.append(CompensationDecision(
                    effect_id=effect.effect_id,
                    action=TaskRecoveryAction.COMPENSATE,
                    tool_name=tool_name,
                    arguments=arguments,
                    reason="committed effect has an executable compensation action",
                ))
            else:
                decisions.append(CompensationDecision(
                    effect_id=effect.effect_id,
                    action=TaskRecoveryAction.REQUEST_USER,
                    reason=(
                        "committed effect compensation is not auto-enabled "
                        "or lacks compensation_tool"),
                    requires_user=True,
                ))
        elif status in {
            SideEffectStatus.COMPENSATED,
            SideEffectStatus.NOT_APPLIED,
        }:
            decisions.append(CompensationDecision(
                effect_id=effect.effect_id,
                action=TaskRecoveryAction.REUSE_COMPLETED,
                reason=f"effect already {status.value}; skip compensation",
            ))
        elif status is SideEffectStatus.PENDING:
            decisions.append(CompensationDecision(
                effect_id=effect.effect_id,
                action=TaskRecoveryAction.WAIT,
                reason="effect is still pending; wait before compensation",
                requires_user=True,
            ))
        else:
            decisions.append(CompensationDecision(
                effect_id=effect.effect_id,
                action=TaskRecoveryAction.REQUEST_USER,
                reason=(
                    "effect outcome is unknown; verify before any "
                    "compensation"),
                requires_user=True,
            ))
    return tuple(decisions)


__all__ = [
    "CompensationDecision",
    "SideEffectRecoveryProjection",
    "TaskRecoveryAction",
    "TaskRecoveryProjection",
    "decide_side_effect_recovery",
    "plan_compensation_transaction",
    "project_task_recovery",
]
