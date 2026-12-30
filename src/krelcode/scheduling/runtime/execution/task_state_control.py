"""State mutations and reconnect operations for LocalTaskRuntime."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Mapping, Optional, cast

from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import DurabilityProfile
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeStateRef,
    RuntimeTaskState,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.contracts.gateway_routing_policy import RoutingTaskState
from krelcode.contracts.task_lifecycle import EventLogIntegrityResult, TaskContinuation, TaskEventCursor, TaskEventCompactionResult, TaskEventRetentionPolicy, TaskRecoveryCheck, TaskRecoveryDecision, TaskResultLocation
from krelcode.contracts.task_lifecycle import TaskErrorClass
from .task_event_commit import (
    defer_or_persist,
    flush_journal as flush_journal_helper,
)
from krelcode.contracts.task_attachment import TaskAttachment
from krelcode.contracts.side_effects import (
    SideEffectCommitPhase,
    SideEffectIdempotencyCapability,
    SideEffectStatus,
    SideEffectSubmissionCertainty,
    TaskSideEffectRecord,
)
from krelcode.contracts.side_effects_derivation import evaluate_side_effect_replay
from krelcode.contracts.task_phase import TaskPhaseDescriptor, TaskPhaseStatus
from .task_events import LocalTaskEventJournal
from krelcode.contracts.task_errors import RuntimeSideEffectRecoveryRequired, RuntimeStateCommitError


class TaskStateControlMixin:
    events: LocalTaskEventJournal
    _states: dict[str, RuntimeTaskState]

    def task(self, task_id: str) -> RuntimeTask:
        raise NotImplementedError

    def inspect(self, task_id: str) -> RuntimeTaskState:
        raise NotImplementedError

    def _persist(self, *, force: bool = False) -> bool:
        raise NotImplementedError

    async def flush_journal(self, timeout: Optional[float] = None) -> int:
        """终态/审批/副作用前的落盘栅栏；无提交者时为 0（同步写已完成）。"""
        return await flush_journal_helper(self, timeout)

    def _persist_with_pointer(
        self,
        task_id: str,
        *,
        force: bool = False,
    ) -> bool:
        persisted = self._persist(force=force)
        if persisted and bool(getattr(self, "last_persist_durable", True)):
            update = getattr(self, "update_state_pointer", None)
            if callable(update):
                update(task_id)
        return persisted

    def _commit_mutation(
        self,
        task_id: str,
        previous: RuntimeTaskState,
        updated: RuntimeTaskState,
        *,
        event_type: str,
        payload: Mapping[str, object],
        event_id: str = "",
        publish_notification: bool = True,
    ) -> RuntimeTaskState:
        flush = getattr(self, "_flush_progress_before_event", None)
        if callable(flush):
            flush(task_id, event_type)
        self._states[task_id] = updated
        append = getattr(self, "_append_trace", None)
        if callable(append):
            cursor = append(
                task_id,
                event_type,
                payload,
                event_id=event_id,
                expected_state_sequence=previous.sequence,
                resulting_state_sequence=updated.sequence,
                publish_notification=publish_notification,
            )
            if cursor is None:
                self._states[task_id] = previous
                raise RuntimeStateCommitError(
                    f"{event_type} event append failed")
            critical = event_type.startswith((
                "checkpoint",
                "side_effect",
                "recovery",
                "workspace_state",
                "task_result",
                "task_state_transition",
                "routing_state",
            ))
            profile = str(getattr(
                self,
                "durability_profile",
                DurabilityProfile.BALANCED,
            ))
            force = event_type.startswith("checkpoint") or (
                critical and profile != DurabilityProfile.EPHEMERAL.value)
            if critical or force:
                # 关键事件（检查点/副作用/终态/结果）必须当场落盘。
                if self._persist_with_pointer(task_id, force=True):
                    sync = getattr(self, "_sync_state_pointer", None)
                    if callable(sync):
                        sync(task_id, cursor)
            else:
                defer_or_persist(self, task_id, cursor=cursor)
            return self.inspect(task_id)
        self._persist_with_pointer(task_id)
        return self.inspect(task_id)

    def side_effect_retry_error(
        self,
        task_id: str,
    ) -> RuntimeSideEffectRecoveryRequired | None:
        replay = evaluate_side_effect_replay(
            self.inspect(task_id).side_effects)
        if replay.allowed:
            return None
        return RuntimeSideEffectRecoveryRequired(replay)

    def state_ref(self, task_id: str) -> RuntimeStateRef:
        state = self.inspect(task_id)
        return RuntimeStateRef(
            state_id=f"{task_id}:{state.sequence}",
            task_id=task_id,
            turn_id=state.turn_id,
            sequence=state.sequence,
            updated_at=state.updated_at,
            checkpoint=state.checkpoint,
            workspace_id=state.workspace_id,
            workspace_generation=state.workspace_generation,
            workspace_snapshot_id=state.workspace_snapshot_id,
            artifact_refs=state.artifact_refs,
            evidence_refs=state.evidence_refs,
            execution_epoch=state.execution_epoch,
            fence_token=state.fence_token,
            environment_template_id=state.environment_template_id,
            environment_template_version=state.environment_template_version,
            environment_template_digest=state.environment_template_digest,
            dependency_lock_digest=state.dependency_lock_digest,
            base_snapshot_id=state.base_snapshot_id,
            reset_generation=state.reset_generation,
        )

    def checkpoint(self, task_id: str) -> RuntimeCheckpointRef | None:
        return self.inspect(task_id).checkpoint

    def record_checkpoint(
        self,
        task_id: str,
        checkpoint: RuntimeCheckpointRef,
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        updated = replace(
            state,
            checkpoint=checkpoint,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        capture = getattr(self, "capture_recovery_bundle", None)
        if callable(capture):
            checkpoint = capture(checkpoint, updated)
            updated = replace(updated, checkpoint=checkpoint)
        register = getattr(self, "register_checkpoint_object", None)
        if callable(register):
            register(checkpoint, updated)
        return self._commit_mutation(
            task_id,
            state,
            updated,
            event_type="checkpoint_recorded",
            payload={
                "checkpoint_id": checkpoint.checkpoint_id,
                "checkpoint_kind": checkpoint.kind,
                "safe_to_resume": checkpoint.safe_to_resume,
                "state_snapshot_id": checkpoint.state_snapshot_id,
            },
        )

    def record_waiting(
        self,
        task_id: str,
        condition: WaitCondition,
        *,
        allow_terminal: bool = False,
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        if state.status.terminal and not allow_terminal:
            return state
        transition = getattr(self, "_transition", None)
        if callable(transition):
            transition(
                task_id,
                RuntimeTaskStatus.WAITING,
                lease=state.lease,
                reason=condition.reason,
                extra={
                    "wait_reason": condition.reason,
                    "wait_kind": WaitKind(condition.kind).value,
                    "resume_token": (
                        condition.resume_token or condition.request_id),
                    "waiting_since": time.time(),
                    "resumed_at": None,
                },
            )
            return self.inspect(task_id)
        updated = replace(
            state,
            status=RuntimeTaskStatus.WAITING,
            sequence=state.sequence + 1,
            wait_reason=condition.reason,
            wait_kind=WaitKind(condition.kind).value,
            resume_token=condition.resume_token or condition.request_id,
            waiting_since=time.time(),
            resumed_at=None,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        self._persist_with_pointer(task_id)
        return updated

    def record_resumed(self, task_id: str) -> RuntimeTaskState:
        state = self.inspect(task_id)
        if state.status is not RuntimeTaskStatus.WAITING:
            return state
        transition = getattr(self, "_transition", None)
        if callable(transition):
            transition(
                task_id,
                RuntimeTaskStatus.RUNNING,
                lease=state.lease,
                reason="wait condition satisfied",
                extra={"resumed_at": time.time()},
            )
            return self.inspect(task_id)
        updated = replace(
            state,
            status=RuntimeTaskStatus.RUNNING,
            sequence=state.sequence + 1,
            resumed_at=time.time(),
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        self._persist_with_pointer(task_id)
        return updated

    def record_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        event_id: str = "",
        publish_notification: bool = True,
        increment_state_sequence: bool = True,
    ) -> TaskEventCursor:
        commit_event = getattr(self, "_commit_state_event", None)
        if callable(commit_event):
            return cast(
                TaskEventCursor,
                commit_event(
                    task_id,
                    payload,
                    event_type=event_type,
                    event_id=event_id,
                    increment_state_sequence=increment_state_sequence,
                    publish_notification=publish_notification,
                ),
            )
        task = self.task(task_id)
        cursor = self.events.append(
            task_id,
            payload,
            event_type=event_type,
            parent_task_id=task.parent_task_id,
            event_id=event_id,
        )
        state = self.inspect(task_id)
        self._states[task_id] = replace(
            state,
            event_cursor=cursor,
            sequence=(
                state.sequence + 1
                if increment_state_sequence else state.sequence),
            updated_at=time.time(),
        )
        # 事件本身已同步进 journal（游标是它的返回值），状态快照可以
        # 交给单写者：终态/审批前由 flush 栅栏保证落盘。
        defer_or_persist(self, task_id)
        return cursor

    def record_task_phase(
        self,
        task_id: str,
        phase: TaskPhaseDescriptor | Mapping[str, object],
        *,
        event_id: str = "",
        event_type: str = "task_phase",
        payload: Mapping[str, object] | None = None,
        publish_notification: bool = True,
    ) -> RuntimeTaskState:
        descriptor = (
            phase if isinstance(phase, TaskPhaseDescriptor)
            else TaskPhaseDescriptor.from_dict(phase)
        )
        previous = self.inspect(task_id)
        task = self.task(task_id)
        known_phase = previous.phase or task.phase
        if known_phase is not None and (
            descriptor.kind != known_phase.kind
            or descriptor.version != known_phase.version
        ):
            raise ValueError(
                "Task phase kind/version 不能在同一 RuntimeTask 中改变")
        if (
            descriptor.session_id
            and task.origin_session_id
            and descriptor.session_id != task.origin_session_id
        ):
            raise ValueError("Task phase Session 与 RuntimeTask 不一致")
        if (
            descriptor.parent_task_id
            and task.parent_task_id
            and descriptor.parent_task_id != task.parent_task_id
        ):
            raise ValueError("Task phase parent 与 RuntimeTask 不一致")
        updated = replace(
            previous,
            phase=descriptor,
            sequence=previous.sequence + 1,
            updated_at=time.time(),
        )
        return self._commit_mutation(
            task_id,
            previous,
            updated,
            event_type=event_type,
            payload={
                **dict(payload or {}),
                "phase": (
                    payload.get("phase")
                    if payload is not None and payload.get("phase")
                    else TaskPhaseStatus(descriptor.status).value),
                "task_phase": descriptor.to_dict(),
            },
            event_id=event_id,
            publish_notification=publish_notification,
        )

    def read_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> tuple[Mapping[str, object], ...]:
        self.task(task_id)
        return tuple(self.events.read(
            task_id,
            after_sequence=after_sequence,
            limit=limit,
        ))

    def verify_events(self, task_id: str) -> EventLogIntegrityResult:
        self.task(task_id)
        return self.events.verify(
            task_id,
            expected_cursor=self.inspect(task_id).event_cursor,
        )

    def compact_events(
        self,
        task_id: str,
        policy: TaskEventRetentionPolicy | None = None,
    ) -> TaskEventCompactionResult:
        self.task(task_id)
        return self.events.compact(task_id, policy)

    def attach(self, task_id: str) -> TaskAttachment:
        state = self.inspect(task_id)
        return TaskAttachment(
            task_id=task_id,
            cursor=state.event_cursor,
            status=state.status.value,
            result=state.result,
            error=state.error_info,
            continuation=state.continuation,
            side_effects=state.side_effects,
            recovery_decision=state.recovery_decision,
            recovery_action=state.recovery_action.to_dict(),
            metadata={
                "parent_task_id": state.parent_task_id,
                "root_task_id": state.root_task_id,
                "creator": state.creator,
                "executor": state.executor,
                "cancel_requested": state.cancel_requested,
            },
        )

    def record_result(
        self,
        task_id: str,
        result: TaskResultLocation,
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        updated = replace(
            state,
            result=result,
            error="",
            error_info=None,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        if state.status.terminal:
            self._states[task_id] = updated
            if not self._persist(force=True):
                raise RuntimeError(
                    str(getattr(self, "last_persist_error", ""))
                    or "terminal workspace state persist failed")
            update_pointer = getattr(self, "update_state_pointer", None)
            if callable(update_pointer):
                update_pointer(
                    task_id,
                    workspace_generation=updated.workspace_generation,
                    workspace_snapshot_id=updated.workspace_snapshot_id,
                    artifact_refs=updated.artifact_refs,
                    evidence_refs=updated.evidence_refs,
                )
            return updated
        return self._commit_mutation(
            task_id,
            state,
            updated,
            event_type="task_result_recorded",
            payload={
                "result": result.to_dict(),
            },
        )

    def record_routing_state(
        self,
        task_id: str,
        routing_state: RoutingTaskState,
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        if state.status.terminal:
            return state
        updated = replace(
            state,
            routing_state=replace(
                routing_state,
                updated_at=time.time(),
            ),
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        return self._commit_mutation(
            task_id,
            state,
            updated,
            event_type="routing_state_changed",
            payload={
                "cache_epoch": routing_state.cache_epoch,
                "cache_epoch_reason": routing_state.cache_epoch_reason,
                "task_family": routing_state.task_family,
                "turn_model_pin": (
                    routing_state.turn_model_pin.to_dict()
                    if routing_state.turn_model_pin is not None else None
                ),
            },
        )

    def record_side_effect(
        self,
        task_id: str,
        side_effect: TaskSideEffectRecord,
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        effects = tuple(
            side_effect if item.effect_id == side_effect.effect_id else item
            for item in state.side_effects
        )
        if not any(
            item.effect_id == side_effect.effect_id
            for item in state.side_effects
        ):
            effects = (*state.side_effects, side_effect)
        updated = replace(
            state,
            side_effects=effects,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        return self._commit_mutation(
            task_id,
            state,
            updated,
            event_type="side_effect_recorded",
            payload={
                "effect_id": side_effect.effect_id,
                "status": SideEffectStatus(side_effect.status).value,
                "commit_phase": SideEffectCommitPhase(
                    side_effect.commit_phase).value,
            },
        )

    def update_side_effect(
        self,
        task_id: str,
        effect_id: str,
        status: SideEffectStatus | str,
        *,
        compensation: str = "",
        external_object_id: str = "",
        external_object_type: str = "",
        external_system: str = "",
        idempotency_capability: (
            SideEffectIdempotencyCapability | str | None) = None,
        idempotency_scope: str = "",
        capability_verified_at: float | None = None,
        submission_certainty: (
            SideEffectSubmissionCertainty | str | None) = None,
        provider_receipt_id: str = "",
        provider_receipt_digest: str = "",
        pre_effect_checkpoint_id: str = "",
        post_effect_checkpoint_id: str = "",
        commit_phase: SideEffectCommitPhase | str | None = None,
        authoritative_query: Mapping[str, object] | None = None,
        authoritative_result: Mapping[str, object] | None = None,
        evidence: Mapping[str, object] | None = None,
        preflight: Mapping[str, object] | None = None,
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        effects: list[TaskSideEffectRecord] = []
        matched = False
        matched_phase = SideEffectCommitPhase.PREPARED
        for item in state.side_effects:
            if item.effect_id != effect_id:
                effects.append(item)
                continue
            matched = True
            updated_effect = replace(
                item,
                status=SideEffectStatus(status),
                compensation=compensation or item.compensation,
                external_object_id=(
                    external_object_id or item.external_object_id),
                external_object_type=(
                    external_object_type or item.external_object_type),
                external_system=(
                    external_system or item.external_system),
                idempotency_capability=(
                    SideEffectIdempotencyCapability(
                        idempotency_capability)
                    if idempotency_capability is not None
                    else item.idempotency_capability),
                idempotency_scope=(
                    idempotency_scope or item.idempotency_scope),
                capability_verified_at=(
                    max(0.0, float(capability_verified_at))
                    if capability_verified_at is not None
                    else item.capability_verified_at),
                submission_certainty=(
                    SideEffectSubmissionCertainty(submission_certainty)
                    if submission_certainty is not None
                    else item.submission_certainty),
                provider_receipt_id=(
                    provider_receipt_id or item.provider_receipt_id),
                provider_receipt_digest=(
                    provider_receipt_digest
                    or item.provider_receipt_digest),
                pre_effect_checkpoint_id=(
                    pre_effect_checkpoint_id
                    or item.pre_effect_checkpoint_id),
                post_effect_checkpoint_id=(
                    post_effect_checkpoint_id
                    or item.post_effect_checkpoint_id),
                commit_phase=(
                    SideEffectCommitPhase(commit_phase)
                    if commit_phase is not None
                    else item.commit_phase),
                authoritative_query={
                    **dict(item.authoritative_query),
                    **dict(authoritative_query or {}),
                },
                authoritative_result={
                    **dict(item.authoritative_result),
                    **dict(authoritative_result or {}),
                },
                preflight={
                    **dict(item.preflight),
                    **dict(preflight or {}),
                },
                evidence={
                    **dict(item.evidence),
                    **dict(evidence or {}),
                },
            )
            matched_phase = SideEffectCommitPhase(updated_effect.commit_phase)
            effects.append(updated_effect)
        if not matched:
            raise KeyError(f"未知 side effect: {effect_id}")
        error_info = state.error_info
        compensation_failed = any(
            SideEffectStatus(item.status)
            is SideEffectStatus.COMPENSATION_FAILED
            for item in effects
        )
        if (
            error_info is not None
            and TaskErrorClass(error_info.category)
            is TaskErrorClass.CANCELLED
        ):
            error_info = replace(
                error_info,
                details={
                    **dict(error_info.details),
                    "compensation_required": any(
                        SideEffectStatus(item.status)
                        is SideEffectStatus.COMMITTED
                        for item in effects
                    ),
                    "compensation_failed": compensation_failed,
                    "requires_human": (
                        bool(error_info.details.get("requires_human"))
                        or compensation_failed
                    ),
                },
            )
        elif error_info is not None and compensation_failed:
            error_info = replace(
                error_info,
                details={
                    **dict(error_info.details),
                    "compensation_failed": True,
                    "requires_human": True,
                },
            )
        updated = replace(
            state,
            side_effects=tuple(effects),
            error_info=error_info,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        return self._commit_mutation(
            task_id,
            state,
            updated,
            event_type="side_effect_updated",
            payload={
                "effect_id": effect_id,
                "status": SideEffectStatus(status).value,
                "external_object_id": external_object_id,
                "external_system": external_system,
                "commit_phase": matched_phase.value,
            },
        )

    def record_continuation(
        self,
        task_id: str,
        continuation: TaskContinuation,
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        updated = replace(
            state,
            continuation=continuation,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        return self._commit_mutation(
            task_id,
            state,
            updated,
            event_type="continuation_recorded",
            payload={
                "recovery_checkpoint_id": (
                    continuation.recovery_checkpoint_id),
            },
        )

    def record_workspace_state(
        self,
        task_id: str,
        *,
        workspace_generation: int,
        workspace_snapshot_id: str = "",
        artifact_refs: tuple[str, ...] = (),
        evidence_refs: tuple[str, ...] = (),
    ) -> RuntimeTaskState:
        state = self.inspect(task_id)
        updated = replace(
            state,
            workspace_generation=max(
                state.workspace_generation,
                max(0, int(workspace_generation)),
            ),
            workspace_snapshot_id=(
                str(workspace_snapshot_id or "")
                or state.workspace_snapshot_id),
            artifact_refs=tuple(dict.fromkeys(
                (*state.artifact_refs, *artifact_refs))),
            evidence_refs=tuple(dict.fromkeys(
                (*state.evidence_refs, *evidence_refs))),
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        return self._commit_mutation(
            task_id,
            state,
            updated,
            event_type="workspace_state_recorded",
            payload={
                "workspace_generation": updated.workspace_generation,
                "workspace_snapshot_id": (
                    updated.workspace_snapshot_id),
                "artifact_refs": list(updated.artifact_refs),
                "evidence_refs": list(updated.evidence_refs),
            },
        )


def unsafe_checkpoint_recovery(
    task_id: str,
    checkpoint: RuntimeCheckpointRef | None,
    continuation: TaskContinuation | None,
    side_effects: tuple[TaskSideEffectRecord, ...] = (),
) -> TaskRecoveryDecision | None:
    replay = evaluate_side_effect_replay(side_effects)
    if replay.allowed:
        if checkpoint is None or checkpoint.safe_to_resume:
            return None
        resolved_ids = {
            item.effect_id for item in side_effects
            if SideEffectStatus(item.status) in {
                SideEffectStatus.NOT_APPLIED,
                SideEffectStatus.COMPENSATED,
                SideEffectStatus.COMMITTED,
            }
        }
        if (
            checkpoint.pending_side_effects
            and set(checkpoint.pending_side_effects) <= resolved_ids
        ):
            return None
    if not replay.allowed:
        reason = replay.reason
        blocking_ids = replay.blocking_effect_ids
    else:
        reason = "checkpoint has unresolved side effects"
        blocking_ids = (
            checkpoint.pending_side_effects if checkpoint is not None else ())
    return TaskRecoveryDecision(
        allowed=False,
        requires_user=True,
        checks=(TaskRecoveryCheck(
            code="checkpoint.safe_to_resume",
            passed=False,
            reason=reason,
            evidence={
                "checkpoint_id": (
                    checkpoint.checkpoint_id
                    if checkpoint is not None else ""),
                "pending_side_effects": list(blocking_ids),
            },
        ),),
        continuation=continuation,
        metadata={"task_id": task_id},
    )


__all__ = ["TaskStateControlMixin", "unsafe_checkpoint_recovery"]
