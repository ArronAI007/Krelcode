"""Task/session start validation for the harness runtime."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import time
from typing import Callable, Mapping, Optional, Sequence, cast

from krelcode.decision.agent.turn.entry.query import QuerySession
from krelcode.decision.agent.turn.tool.side_effect_runtime import record_side_effect_event
from krelcode.decision.agent.turn.tool.wait_projection import record_wait_record, resolve_wait_record
from krelcode.contracts.business_document import (
    BusinessDocument,
    BusinessDocumentMigration,
    BusinessDocumentPatch,
    BusinessDocumentSchema,
)
from krelcode.contracts.checkpoint import (
    CheckpointMetricsSummary,
    CheckpointPruneResult,
    CheckpointRetentionPolicy,
    CheckpointTrigger,
    IncrementalCheckpointDecision,
)
from krelcode.contracts.gateway_routing_policy import RoutingTaskState
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.contracts.runtime_ports import RuntimeContinuationPort
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeStateRef,
    RuntimeTaskState,
)
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.session_commit import (
    SessionCommitPort,
    SessionCommitRequest,
)
from krelcode.contracts.state_pointers import CrossStoreCommitResult
from krelcode.contracts.task_attachment import TaskAttachment
from krelcode.contracts.task_lifecycle import (
    EventLogIntegrityResult,
    TaskEventCompactionResult,
    TaskEventRetentionPolicy,
)
from krelcode.contracts.task_phase import TaskPhaseDescriptor
from krelcode.contracts.task_session_binding import TaskSessionBinding
from krelcode.contracts.tool_invocation import ModelToolDispatch
from krelcode.contracts.waiting import WaitExecutionStrategy, WaitRecord
from krelcode.core.context_events import (
    CompactCheckpointCreated,
    ContextCheckpointCreated,
)
from krelcode.core.events import (
    AgentEvent,
    LoopPhaseChanged,
    RunStarted,
    TaskStateChanged,
)


class RuntimeSessionValidationMixin:
        def _validate_task_session_start(
            self,
            *,
            task_id: str,
            session_id: str,
            runtime_execution_id: str,
        ) -> None:
            if (
                self.task_session_bindings is None
                or self.task_runtime is None
                or not task_id
            ):
                return
            try:
                state = self.task_runtime.inspect(task_id)
            except KeyError:
                return
            binding = self.task_session_bindings.for_task(task_id)
            if binding is None:
                get_task = getattr(self.task_runtime, "task", None)
                task = get_task(task_id) if callable(get_task) else None
                origin_session_id = str(
                    getattr(task, "origin_session_id", "") or "")
                requested_session_id = str(session_id or "")
                if (
                    not origin_session_id
                    or not requested_session_id
                    or requested_session_id == origin_session_id
                ):
                    return
                raise RuntimeError(
                    f"Task {task_id} 跨 Session 继续需要显式 "
                    "TaskSessionBinding")
            identity = self.runtime_identity
            decision = self.task_session_bindings.verify(
                binding_id=binding.binding_id,
                task_id=task_id,
                session_id=session_id,
                tenant_id=identity.tenant_id,
                principal_id=identity.principal_id,
                checkpoint_id=(
                    state.checkpoint.checkpoint_id
                    if state.checkpoint is not None else ""),
                workspace_id=state.workspace_id,
                environment_id=state.environment_digest,
            )
            if not decision.allowed:
                raise RuntimeError(
                    "TaskSessionBinding 校验失败: "
                    + "; ".join(decision.reasons))

        def set_continuation(
            self,
            continuation: Optional[RuntimeContinuationPort],
        ) -> None:
            self.query_engine.continuation = continuation

        def bind_task_session(
            self,
            binding: TaskSessionBinding,
        ) -> TaskSessionBinding:
            if self.task_session_bindings is None:
                raise RuntimeError("TaskSessionBinding store 未配置")
            return self.task_session_bindings.bind(binding)

        def task_session_binding(
            self,
            task_id: str,
        ) -> TaskSessionBinding | None:
            if self.task_session_bindings is None:
                return None
            return self.task_session_bindings.for_task(task_id)

        def revoke_task_session(
            self,
            binding_id: str,
            *,
            actor_id: str,
            reason: str,
        ) -> TaskSessionBinding:
            if self.task_session_bindings is None:
                raise RuntimeError("TaskSessionBinding store 未配置")
            return self.task_session_bindings.revoke(
                binding_id,
                actor_id=actor_id,
                reason=reason,
            )

        def register_business_document_schema(
            self,
            schema: BusinessDocumentSchema,
        ) -> None:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            register = getattr(self.business_documents, "register_schema", None)
            if not callable(register):
                raise RuntimeError("BusinessDocument schema registry unavailable")
            register(schema)

        def register_business_document_migration(
            self,
            migration: BusinessDocumentMigration,
        ) -> None:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            register = getattr(
                self.business_documents, "register_migration", None)
            if not callable(register):
                raise RuntimeError(
                    "BusinessDocument migration registry unavailable")
            register(migration)

        def create_business_document(
            self,
            document: BusinessDocument,
        ) -> BusinessDocument:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            create = getattr(self.business_documents, "create", None)
            if not callable(create):
                raise RuntimeError("BusinessDocument create unavailable")
            return cast(BusinessDocument, create(document))

        def commit_business_document(
            self,
            patch: BusinessDocumentPatch,
        ) -> BusinessDocument:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            return self.business_documents.commit(patch)

        def business_document(
            self,
            document_id: str,
        ) -> BusinessDocument | None:
            if self.business_documents is None:
                return None
            return self.business_documents.get(document_id)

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
            if self.task_runtime is None:
                raise RuntimeError("Runtime 未配置 task runtime")
            return self.task_runtime.record_task_phase(
                task_id,
                phase,
                event_id=event_id,
                event_type=event_type,
                payload=payload,
                publish_notification=publish_notification,
            )

        def task_phase(self, task_id: str) -> TaskPhaseDescriptor | None:
            if self.task_runtime is None:
                return None
            return self.task_runtime.inspect(task_id).phase

        def commit_session_changes(
            self,
            request: SessionCommitRequest,
            *,
            invalidate: Callable[[str], object] | None = None,
        ) -> CrossStoreCommitResult:
            """Commit a document patch and ordered Task events as one Session change."""
            return self._require_session_commit().commit(
                request, invalidate=invalidate)

        def recover_pending_commits(
            self,
            *,
            invalidate: Callable[[str], object] | None = None,
        ) -> tuple[str, ...]:
            results = self._require_session_commit().recover_pending(
                invalidate=invalidate)
            return tuple(
                str(result.metadata.get("transaction_id") or "")
                for result in results
                if result.metadata.get("transaction_id")
            )

        def _require_session_commit(self) -> SessionCommitPort:
            if self.session_commit is None:
                raise RuntimeError("Session commit 端口未配置")
            return self.session_commit

        async def _record_routing_state_event(self, event: AgentEvent) -> None:
            if self.task_runtime is None or self._query is None:
                return
            if isinstance(event, RunStarted):
                state = self.task_runtime.inspect(self._query.task_id)
                routing = state.routing_state
                if (
                    routing.turn_model_pin is None
                    and routing.cache_epoch in {"", "0"}
                    and not routing.cache_epoch_reason
                ):
                    return
                restore = getattr(
                    self._turn, "restore_model_routing_state", None)
                if callable(restore):
                    restore(routing)
                return

        async def _persist_routing_state(
            self,
            routing_state: RoutingTaskState,
        ) -> None:
            if self.task_runtime is None or self._query is None:
                return
            self.task_runtime.record_routing_state(
                self._query.task_id,
                routing_state,
            )


        async def _load_pending_tool_dispatch(
            self,
            step: int,
        ) -> ModelToolDispatch | None:
            if self.task_runtime is None or self._query is None:
                return None
            phase = self.task_runtime.inspect(self._query.task_id).phase
            if phase is None:
                return None
            raw = phase.checkpoint.get("model_tool_dispatch")
            if not isinstance(raw, Mapping):
                return None
            dispatch = ModelToolDispatch.from_dict(raw)
            return dispatch if dispatch.step == step else None

        async def _record_checkpoint_event(self, event: AgentEvent) -> None:
            """Project Harness checkpoint events into physical task state."""
            if self.task_runtime is None or self._query is None:
                return
            if isinstance(event, LoopPhaseChanged):
                if event.phase == "waiting":
                    raw_wait = event.transition.get("waiting")
                    wait = raw_wait if isinstance(raw_wait, Mapping) else {}
                    self.task_runtime.record_waiting(
                        self._query.task_id,
                        WaitCondition(
                            kind=str(wait.get("kind") or WaitKind.EXTERNAL_EVENT.value),
                            request_id=str(wait.get("request_id") or ""),
                            reason=str(wait.get("reason") or event.reason),
                            resume_token=str(wait.get("resume_token") or ""),
                            deadline_at=(
                                float(wait["deadline_at"])
                                if wait.get("deadline_at") is not None else None
                            ),
                        ),
                    )
                    continuation = None
                    capture = getattr(
                        self.query_engine.continuation, "capture_current", None)
                    if callable(capture):
                        try:
                            continuation = capture(task_id=self._query.task_id)
                            self.task_runtime.record_continuation(
                                self._query.task_id,
                                continuation,
                            )
                        except (KeyError, RuntimeError):
                            pass
                    suspend_result = await self._suspend_environment_for_waiting(
                        self._query.task_id,
                        wait,
                    )
                    if (
                        suspend_result.decision.allowed_to_suspend
                        and not suspend_result.suspended
                    ):
                        self._record_hitl_failure("suspend")
                    if callable(capture):
                        try:
                            continuation = capture(
                                task_id=self._query.task_id)
                            self.task_runtime.record_continuation(
                                self._query.task_id,
                                continuation,
                            )
                        except (KeyError, RuntimeError):
                            pass
                    wait_record = record_wait_record(
                        self.wait_store,
                        task_id=self._query.task_id,
                        session_id=self._session_id,
                        wait=wait,
                        continuation=continuation,
                        decision=suspend_result.decision,
                        suspend_result=suspend_result,
                    )
                    if (
                        wait_record is not None
                        and wait_record.approval_case_id
                        and self.approval_case_store is not None
                    ):
                        bind_wait = getattr(
                            self.approval_case_store, "bind_wait", None)
                        if callable(bind_wait):
                            try:
                                bind_wait(
                                    wait_record.approval_case_id,
                                    wait_record.wait_id,
                                )
                            except KeyError:
                                pass
                    request_checkpoint = getattr(
                        self.task_runtime, "request_checkpoint", None)
                    if callable(request_checkpoint):
                        kind = str(wait.get("kind") or "external_event")
                        request_checkpoint(
                            self._query.task_id,
                            (
                                CheckpointTrigger.APPROVAL
                                if kind == "approval"
                                else CheckpointTrigger.WAITING
                            ),
                            reason=f"task entered {kind} wait",
                            metadata={
                                "wait_id": (
                                    wait_record.wait_id
                                    if wait_record is not None else ""),
                                "resume_token": str(
                                    wait.get("resume_token")
                                    or wait.get("request_id") or ""),
                            },
                        )
                elif event.previous_phase == "waiting":
                    wait_pending: tuple[WaitRecord, ...] = ()
                    find_pending = getattr(
                        self.wait_store, "find_pending", None)
                    if callable(find_pending):
                        wait_pending = find_pending(
                            task_id=self._query.task_id)
                    record = wait_pending[0] if wait_pending else None
                    try:
                        await self._resume_environment_from_waiting(
                            self._query.task_id,
                            record,
                        )
                    except Exception:
                        strategy = (
                            record.strategy if record is not None
                            else WaitExecutionStrategy.RUNNING
                        )
                        self._record_hitl_failure(
                            "restore"
                            if WaitExecutionStrategy(strategy) in {
                                WaitExecutionStrategy.DEEP_SUSPEND,
                                WaitExecutionStrategy.WORKSPACE_ONLY,
                            }
                            else "resume"
                        )
                        raise
                    resolve_wait_record(self.wait_store, self._query.task_id)
                    self.task_runtime.record_resumed(self._query.task_id)
                return
            if isinstance(event, ContextCheckpointCreated):
                task_state = self.task_runtime.inspect(self._query.task_id)
                pending = _pending_side_effect_ids(task_state)
                checkpoint = RuntimeCheckpointRef(
                    checkpoint_id=event.checkpoint_id,
                    kind="context",
                    session_id=event.session_id or self._session_id,
                    turn_id=event.turn_id or self._query.turn_id,
                    task_id=self._query.task_id,
                    digest=event.history_hash,
                    safe_to_resume=not pending,
                    state_snapshot_id=self.task_runtime.state_ref(
                        self._query.task_id).state_id,
                    environment_digest=task_state.environment_digest,
                    pending_side_effects=pending,
                    created_at=time.time(),
                    metadata={
                        "checkpoint_trigger": (
                            CheckpointTrigger.TURN_START.value
                            if event.phase == "start"
                            else CheckpointTrigger.TURN_END.value
                        ),
                        "checkpoint_phase": event.phase,
                    },
                )
            elif isinstance(event, CompactCheckpointCreated):
                task_state = self.task_runtime.inspect(self._query.task_id)
                pending = _pending_side_effect_ids(task_state)
                checkpoint = RuntimeCheckpointRef(
                    checkpoint_id=event.checkpoint_id,
                    kind="compact",
                    session_id=self._session_id,
                    turn_id=self._query.turn_id,
                    task_id=self._query.task_id,
                    digest=event.summary_digest,
                    safe_to_resume=not pending,
                    state_snapshot_id=self.task_runtime.state_ref(
                        self._query.task_id).state_id,
                    environment_digest=task_state.environment_digest,
                    pending_side_effects=pending,
                    created_at=time.time(),
                    metadata={
                        "checkpoint_trigger": (
                            CheckpointTrigger.COMPACTION.value),
                        "compact_trigger": event.trigger,
                    },
                )
            else:
                return
            self.task_runtime.record_checkpoint(
                self._query.task_id, checkpoint)
            capture = getattr(self.query_engine.continuation, "capture_current", None)
            if callable(capture):
                try:
                    self.task_runtime.record_continuation(
                        self._query.task_id,
                        capture(
                            task_id=self._query.task_id,
                            checkpoint_id=checkpoint.checkpoint_id,
                        ),
                    )
                except (KeyError, RuntimeError):
                    pass

        async def _record_side_effect_event(self, event: AgentEvent) -> None:
            await record_side_effect_event(self, event, self.loop)


        def inspect_task(self, task_id: Optional[str] = None) -> Optional[RuntimeTaskState]:
            """Return physical state without exposing the underlying asyncio task."""
            if self.task_runtime is None:
                return None
            resolved = task_id or (
                self._query.task_id if self._query is not None else "")
            if not resolved:
                return None
            return self.task_runtime.inspect(resolved)

        def task_state_ref(
            self,
            task_id: Optional[str] = None,
        ) -> Optional[RuntimeStateRef]:
            """Return an opaque immutable reference to the current task state."""
            if self.task_runtime is None:
                return None
            resolved = task_id or (
                self._query.task_id if self._query is not None else "")
            if not resolved:
                return None
            return self.task_runtime.state_ref(resolved)

        def checkpoint_task(
            self,
            task_id: Optional[str] = None,
        ) -> Optional[RuntimeCheckpointRef]:
            """Return the task's latest durable checkpoint reference."""
            if self.task_runtime is None:
                return None
            resolved = task_id or (
                self._query.task_id if self._query is not None else "")
            if not resolved:
                return None
            return self.task_runtime.checkpoint(resolved)

        def detach_task(self, task_id: Optional[str] = None) -> Optional[TaskAttachment]:
            if self.task_runtime is None:
                return None
            resolved = task_id or (
                self._query.task_id if self._query is not None else "")
            if not resolved:
                return None
            if self._query is not None and self._query.task_id == resolved:
                return self._query.detach()
            return self.task_runtime.attach(resolved)

        def task_events(
            self,
            task_id: str,
            *,
            after_sequence: int = 0,
            limit: int = 1_000,
        ) -> Sequence[Mapping[str, object]]:
            if self.task_runtime is None:
                return ()
            return self.task_runtime.read_events(
                task_id,
                after_sequence=after_sequence,
                limit=limit,
            )

        def verify_task_events(
            self,
            task_id: str,
        ) -> EventLogIntegrityResult:
            if self.task_runtime is None:
                raise RuntimeError("task runtime unavailable")
            return self.task_runtime.verify_events(task_id)

        def compact_task_events(
            self,
            task_id: str,
            policy: TaskEventRetentionPolicy | None = None,
        ) -> TaskEventCompactionResult:
            if self.task_runtime is None:
                raise RuntimeError("task runtime unavailable")
            return self.task_runtime.compact_events(task_id, policy)

        def checkpoint_metrics_summary(
            self,
            task_id: str,
        ) -> CheckpointMetricsSummary:
            if self.task_runtime is None:
                raise RuntimeError("task runtime unavailable")
            return self.task_runtime.checkpoint_metrics_summary(task_id)

        def incremental_checkpoint_decision(
            self,
            task_id: str,
        ) -> IncrementalCheckpointDecision:
            if self.task_runtime is None:
                raise RuntimeError("task runtime unavailable")
            return self.task_runtime.incremental_checkpoint_decision(task_id)

        def prune_recovery_bundles(
            self,
            task_id: str,
            policy: CheckpointRetentionPolicy | None = None,
        ) -> CheckpointPruneResult:
            if self.task_runtime is None:
                raise RuntimeError("task runtime unavailable")
            return self.task_runtime.prune_recovery_bundles(task_id, policy)

        def durable_execution_metrics(self, task_id: str) -> dict[str, object]:
            aggregate = getattr(
                self.durable_execution_metrics_store, "aggregate", None)
            if callable(aggregate):
                return dict(aggregate(task_id))
            return {"task_id": task_id}

        def attach_task(self, task_id: str) -> Optional[TaskAttachment]:
            if self.task_runtime is None:
                return None
            try:
                return self.task_runtime.attach(task_id)
            except KeyError:
                return None

        async def cancel_task(self, task_id: str) -> bool:
            if self.task_runtime is None:
                return False
            cancelled = await self.task_runtime.cancel(task_id)
            if cancelled:
                await self.bus.emit(TaskStateChanged(
                    task_id=task_id,
                    state="cancelled",
                    previous_state="cancelling",
                    reason="task cancel requested",
                ))
            return cancelled

        async def pause_task(self, task_id: str) -> bool:
            if self.task_runtime is None:
                return False
            paused = await self.task_runtime.pause(task_id)
            if paused:
                await self.bus.emit(TaskStateChanged(
                    task_id=task_id,
                    state="paused",
                    previous_state="running",
                    reason="task pause requested",
                ))
            return paused

        async def resume_task(self, task_id: str) -> bool:
            if self.task_runtime is None:
                return False
            resumed = await self.task_runtime.resume(task_id)
            if resumed:
                await self.bus.emit(TaskStateChanged(
                    task_id=task_id,
                    state="queued",
                    previous_state="paused",
                    reason="task resume requested",
                ))
            return resumed

        async def recover_task(
            self,
            task_id: str,
            *,
            detach: bool = True,
        ) -> QuerySession:
            if self.task_runtime is None:
                raise RuntimeError("Runtime 未配置 task runtime")
            if self.is_running:
                raise RuntimeError("已有任务正在运行")
            self._query = await self.query_engine.recover(
                task_id, detach=detach, session_id=self._session_id)
            self._task = self._query.task
            return self._query


def _pending_side_effect_ids(state: RuntimeTaskState) -> tuple[str, ...]:
    return tuple(
        item.effect_id for item in state.side_effects
        if SideEffectStatus(item.status) in {
            SideEffectStatus.PENDING,
            SideEffectStatus.UNKNOWN,
        }
    )
