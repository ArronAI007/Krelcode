"""Wait control, wake delivery and approval wake submission."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override,misc"

from __future__ import annotations

import time
from dataclasses import replace
from typing import Mapping, Optional, Sequence, cast
from krelcode.core.events import TaskStateChanged
from krelcode.core.messages import ImageRef
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.environment import EnvironmentInstance
from krelcode.contracts.task_lifecycle import TaskCancelMode
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.workspace_storage import WorkspaceBackendKind, WorkspaceStorageDecision, WorkspaceStorageRequirement
from krelcode.contracts.waiting import WaitExecutionHandlerPort, WaitExecutionPolicy, WaitRecord, WaitRecordStorePort, WakeEvent, WakeInboxPort
from krelcode.contracts.external_state import ExternalObjectRef
from krelcode.contracts.approval_wake import ApprovalWakePayload
from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.decision.agent.turn.entry.runtime_adapter import AsyncCloseResource
from krelcode.decision.agent.turn.tool.wait_executor import WaitRecordExecutor
from krelcode.decision.agent.turn.tool.wait_resume import ResumeProbe, WaitResumeVerifier


from ..model.capacity_values import _active_count, _float_value, _int_value, _ratio


from krelcode.decision.agent.turn.tool.tool_execution_run import (
    CompensationTransactionResult,
    run_compensation_transaction,
)


class RuntimeWaitControlMixin:
    wait_store: WaitRecordStorePort | None
    wake_inbox: WakeInboxPort | None
    wait_resume_verifier: WaitResumeVerifier | None
    wait_executor: WaitRecordExecutor | None
    async def poll_wait(self, record: WaitRecord) -> bool:
        """Refresh one external operation and wake a detached Task."""
        raw_ref = record.metadata.get("external_ref")
        if (
            self.task_runtime is None
            or self.wait_store is None
            or not isinstance(raw_ref, Mapping)
        ):
            return False
        try:
            ref = ExternalObjectRef.from_mapping(raw_ref)
            query = getattr(self.task_runtime, "authoritative_query", None)
            if query is None:
                return False
            observation = await query.query(ref)
        except Exception:
            return False
        now = time.time()
        if observation.state.terminal:
            if self._query is not None and (
                self._query.task_id == record.task_id
            ):
                self.wait_store.update(replace(
                    record,
                    metadata={
                        **dict(record.metadata),
                        "next_poll_at": now + 1.0,
                        "last_observation": observation.to_dict(),
                    },
                ))
                return False
            wake = WakeEvent(
                event_id="",
                task_id=record.task_id,
                source="business_event",
                wait_id=record.wait_id,
                resume_token=record.resume_token,
                session_id=record.session_id,
                event_type="external_operation",
                payload=observation.to_dict(),
            )
            self._validate_task_session_start(
                task_id=record.task_id,
                session_id=record.session_id,
                runtime_execution_id="",
            )
            resume_runtime_wait = getattr(
                self.task_runtime, "resume_waiting_task", None)
            if not callable(resume_runtime_wait):
                return False
            return bool(await resume_runtime_wait(
                record.task_id,
                wake,
                LoopTurnExecutor(
                    self._turn,
                    self.query_engine.continuation,
                    session_id=record.session_id,
                    expected_release=self.query_engine.harness_release,
                ),
            ))
        next_poll = (
            observation.poll_after
            if observation.poll_after > now
            else now + 1.0
        )
        self.wait_store.update(replace(
            record,
            metadata={
                **dict(record.metadata),
                "next_poll_at": min(
                    next_poll,
                    observation.deadline_at
                    if observation.deadline_at is not None
                    else next_poll,
                ),
                "last_observation": observation.to_dict(),
            },
        ))
        return False


    async def deliver_wake(
        self,
        event: WakeEvent,
        record: WaitRecord,
    ) -> bool:
        if self._query is None or self._query.task_id != record.task_id:
            resume_runtime_wait = getattr(
                self.task_runtime, "resume_waiting_task", None)
            if callable(resume_runtime_wait):
                resumed = bool(await resume_runtime_wait(
                    record.task_id,
                    event,
                ))
                if not resumed:
                    self._record_hitl_failure(
                        "approval_resume"
                        if event.event_type == "approval"
                        else "resume")
                return resumed
            return False
        payload = dict(event.payload)
        if event.event_type == "approval":
            resolved = self.resolve_task_approval(
                record.task_id,
                str(payload.get("request_id") or record.resume_token),
                str(payload.get("decision") or "approve"),
            )
            if not resolved:
                self._record_approval_resume_failure(record)
            return resolved
        if event.event_type == "user_input":
            return self.resolve_task_user_input(
                record.task_id,
                str(payload.get("request_id") or record.resume_token),
                str(payload.get("content") or ""),
                action=str(payload.get("action") or "submit"),
            )
        return await self._wake_loop_waiter(
            record.resume_token or record.wait_id)


    def configure_wait_control(
        self,
        *,
        wait_store: WaitRecordStorePort,
        wake_inbox: WakeInboxPort,
        policy: WaitExecutionPolicy | None = None,
        resume_probes: Mapping[str, ResumeProbe] | None = None,
        required_resume_probes: Sequence[str] = (),
    ) -> WaitRecordExecutor:
        self.wait_store = wait_store
        self.wake_inbox = wake_inbox
        self.wait_policy = policy or self.wait_policy
        self.wait_resume_verifier = WaitResumeVerifier(
            probes=resume_probes or {},
            required_probes=required_resume_probes,
        )
        self.wait_executor = WaitRecordExecutor(
            wait_store,
            wake_inbox,
            cast(WaitExecutionHandlerPort, self),
            policy=self.wait_policy,
            interval_seconds=self.wait_executor_interval_seconds,
        )
        self.resource_registry.register(AsyncCloseResource(
            "wait_executor", self.wait_executor.stop))
        return self.wait_executor


    async def submit_approval_wake(
        self,
        payload: ApprovalWakePayload,
    ) -> WakeEvent:
        if self.wake_inbox is None:
            raise RuntimeError("Wake Inbox 未配置")
        get_case = getattr(self.approval_case_store, "get", None)
        case = get_case(payload.approval_case_id) if callable(get_case) else None
        get_wait = getattr(self.wait_store, "get", None)
        wait = get_wait(payload.wait_id) if callable(get_wait) else None
        if case is None or wait is None:
            raise ValueError("approval wake references unknown case or wait")
        errors = payload.validate(case=case, wait=wait)
        if errors:
            raise ValueError("; ".join(errors))
        return self.wake_inbox.enqueue(WakeEvent(
            event_id=payload.event_id,
            task_id=payload.task_id,
            session_id=wait.session_id,
            source="business_event",
            wait_id=payload.wait_id,
            resume_token=wait.resume_token,
            event_type="approval",
            payload=payload.to_mapping(),
        ))


    def reconcile_side_effect(
        self,
        effect_id: str,
        status: SideEffectStatus | str,
        *,
        evidence: Optional[Mapping[str, object]] = None,
        preflight: Optional[Mapping[str, object]] = None,
    ) -> bool:
        if self.task_runtime is None or self._query is None:
            return False
        confirmed = bool(
            (preflight or {}).get("confirmed")
            or (evidence or {}).get("confirmed")
        )
        if not confirmed or not (evidence or preflight):
            return False
        try:
            self.task_runtime.update_side_effect(
                self._query.task_id,
                effect_id,
                status,
                evidence={
                    **dict(evidence or {}),
                    "confirmed": True,
                    "confirmed_by": "runtime-control",
                },
                preflight=preflight,
            )
        except KeyError:
            return False
        return True


    async def compensate_failed_task(
        self,
        task_id: str,
        *,
        execute: object | None = None,
    ) -> CompensationTransactionResult:
        """Run reverse-order opt-in compensation for one terminal task."""
        if self.task_runtime is None:
            return CompensationTransactionResult(
                errors=("task runtime unavailable",))
        state = self.task_runtime.inspect(task_id)
        status = str(getattr(getattr(state, "status", ""), "value", ""))
        if status not in {"failed", "cancelled", "timed_out"}:
            return CompensationTransactionResult(
                errors=(f"task status is {status or 'unknown'}",))
        return await run_compensation_transaction(
            self.task_runtime,
            task_id,
            execute=cast(object, execute) if callable(execute) else None,
            saga_store=getattr(self, "saga_store", None),
        )


    def compensate_side_effect(
        self,
        task_id: str,
        effect_id: str,
        *,
        succeeded: bool,
        compensation: str = "",
        evidence: Optional[Mapping[str, object]] = None,
    ) -> bool:
        if self.task_runtime is None:
            return False
        try:
            self.task_runtime.update_side_effect(
                task_id,
                effect_id,
                (
                    SideEffectStatus.COMPENSATED
                    if succeeded else SideEffectStatus.COMPENSATION_FAILED
                ),
                compensation=compensation,
                evidence=evidence,
            )
        except KeyError:
            return False
        return True


    def choose_workspace_storage(
        self,
        requirement: WorkspaceStorageRequirement,
    ) -> WorkspaceStorageDecision:
        policy = self.workspace_storage_policy
        choose = getattr(policy, "choose", None)
        if not callable(choose):
            raise RuntimeError("Workspace Storage Policy unavailable")
        profile = self.workspace_deployment_profile
        available = [WorkspaceBackendKind.LOCAL_FILESYSTEM]
        if bool(getattr(profile, "shared_filesystem_enabled", False)):
            available.append(WorkspaceBackendKind.SHARED_FILESYSTEM)
        if bool(getattr(profile, "remote_object_storage_enabled", False)):
            available.append(WorkspaceBackendKind.OBJECT_STORAGE)
        return cast(
            WorkspaceStorageDecision,
            choose(
                requirement,
                available=tuple(available),
                remote_object_storage_enabled=bool(getattr(
                    profile, "remote_object_storage_enabled", False)),
                shared_filesystem_available=bool(getattr(
                    profile, "shared_filesystem_enabled", False)),
            ),
        )


    async def run_once(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        runtime_execution_id: str = "",
        parent_task_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> str:
        """执行一次完整 turn；供 headless/API 复用。"""
        query = self.start_query(
            message,
            images=images,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
            agent_contract=agent_contract,
            task_id=task_id,
            runtime_execution_id=runtime_execution_id,
            parent_task_id=parent_task_id,
            idempotency_key=idempotency_key,
            call_id=call_id,
            continuation=continuation,
            cancel_mode=cancel_mode,
            environment=environment,
        )
        async for _ in query.events:
            pass
        return await query.wait()

    async def submit_wait_wake(
        self,
        *,
        task_id: str,
        source: str = "external_message",
        wait_id: str = "",
        resume_token: str = "",
        event_type: str = "",
        payload: Mapping[str, object] | None = None,
    ) -> WakeEvent:
        if self.wake_inbox is None:
            raise RuntimeError("Wake Inbox 未配置")
        return self.wake_inbox.enqueue(WakeEvent(
            event_id="",
            task_id=task_id,
            session_id=self._session_id,
            source=source,
            wait_id=wait_id,
            resume_token=resume_token,
            event_type=event_type,
            payload=payload or {},
        ))


    async def resume_wait(self, record: WaitRecord) -> bool:
        if (
            self._query is None
            or self._query.task_id != record.task_id
        ):
            return False
        return await self._wake_loop_waiter(
            record.resume_token or record.wait_id)


    async def escalate_wait(self, record: WaitRecord) -> bool:
        await self.bus.emit(TaskStateChanged(
            task_id=record.task_id,
            state="waiting",
            previous_state="waiting",
            reason="wait deadline escalated",
            resume_token=record.resume_token,
        ))
        return True

    async def fail_wait(self, record: WaitRecord) -> bool:
        if record.approval_case_id and self.approval_case_store is not None:
            expire = getattr(self.approval_case_store, "expire", None)
            if callable(expire):
                try:
                    expire(record.approval_case_id)
                except KeyError:
                    pass
        if self.task_runtime is None:
            return False
        return await self.task_runtime.cancel(record.task_id)


    async def _wake_loop_waiter(self, request_id: str) -> bool:
        resume = getattr(self._turn, "_resume_waiting", None)
        if not callable(resume):
            return False
        await resume(request_id)
        return True

    def _record_approval_resume_failure(
        self,
        record: WaitRecord,
    ) -> None:
        self._record_hitl_failure("approval_resume")
        case_id = str(record.approval_case_id or "")
        if not case_id or self.approval_case_store is None:
            return
        record_failure = getattr(
            self.approval_case_store, "record_resume_failure", None)
        if callable(record_failure):
            record_failure(case_id)



