"""Bridge a protocol-neutral remote Agent task into the local RuntimeTask."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Optional

from ..contracts.communication import CommunicationContract
from ..contracts.delegation import (
    DelegationAcceptance,
    DelegationCapabilities,
    DelegationContract,
    DelegationParentContext,
)
from ..contracts.remote_task import (
    RemoteAgentTransportPort,
    RemoteRuntimeTaskProjection,
    RemoteTaskEvent,
    RemoteTaskSnapshot,
    select_remote_update_mode,
    submit_remote_task,
)
from krelcode.contracts.remote_task_derivation import project_remote_runtime_status
from krelcode.contracts.remote_update import RemoteTaskUpdateMode
from krelcode.contracts.remote_wire import RemoteTaskControl, RemoteTaskAdmission, RemoteTaskStatus
from krelcode.contracts.remote_agent import RemoteAgentDescriptor, RemoteTaskBinding, RemoteTaskRequest
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort


class RemoteAgentDispatchError(RuntimeError):
    """Remote task ended without an acceptable result."""

    def __init__(
        self,
        message: str,
        snapshot: Optional[RemoteTaskSnapshot] = None,
        admission: RemoteTaskAdmission | None = None,
    ) -> None:
        super().__init__(message)
        self.snapshot = snapshot
        self.admission = admission


ContractFactory = Callable[[RuntimeTask, str], DelegationContract]
EventSink = Callable[[RemoteTaskEvent], None]
StateObserver = Callable[[RuntimeTask, RemoteRuntimeTaskProjection], None]


class RemoteAgentTaskExecutor(RuntimeTaskExecutorPort):
    """Runtime executor for one configured remote Agent route."""

    def __init__(
        self,
        transport: RemoteAgentTransportPort,
        agent_id: str,
        *,
        contract_factory: Optional[ContractFactory] = None,
        on_event: Optional[EventSink] = None,
        state_observer: Optional[StateObserver] = None,
        poll_interval: float = 0.2,
    ) -> None:
        agent_id = str(agent_id or "").strip()
        if not agent_id:
            raise ValueError("RemoteAgentTaskExecutor.agent_id 不能为空")
        self.transport = transport
        self.agent_id = agent_id
        self.contract_factory = contract_factory or contract_for_remote_task
        self.on_event = on_event
        self.state_observer = state_observer
        self.poll_interval = max(0.01, float(poll_interval))
        self._snapshots: dict[str, RemoteTaskSnapshot] = {}
        self._bindings: dict[str, RemoteTaskBinding] = {}
        self._projected_states: dict[
            str, tuple[RemoteTaskStatus, str]] = {}

    async def describe(self) -> RemoteAgentDescriptor:
        return await self.transport.describe(self.agent_id)

    async def execute(self, task: RuntimeTask) -> str:
        local_task_id = str(task.task_id or task.turn_id or "").strip()
        if not local_task_id:
            raise RemoteAgentDispatchError("remote task 缺少 local_task_id")
        if task.deadline_at is not None and time.time() >= task.deadline_at:
            raise RemoteAgentDispatchError("remote task deadline 已过期")
        contract = self.contract_factory(task, self.agent_id)
        trace_state = _trace_state(task)
        descriptor: RemoteAgentDescriptor | None
        try:
            descriptor = await self.transport.describe(self.agent_id)
        except Exception:
            descriptor = None
        callback_url = str(task.metadata.get("remote_callback_url") or "")
        update_mode = select_remote_update_mode(
            str(task.metadata.get("remote_update_mode") or "polling"),
            (
                descriptor.update_modes
                if descriptor is not None else (RemoteTaskUpdateMode.POLLING,)
            ),
            callback_available=bool(callback_url),
        )
        contract_raw = task.metadata.get("communication_contract")
        requested_contract = (
            CommunicationContract.from_dict(contract_raw)
            if isinstance(contract_raw, Mapping) else None)
        submission = await submit_remote_task(self.transport, RemoteTaskRequest(
            local_task_id=local_task_id,
            agent_id=self.agent_id,
            contract=contract,
            application=task.application,
            tenant_id=task.identity.tenant_id,
            principal_id=task.identity.principal_id,
            session_id=task.origin_session_id,
            context_id=str(task.metadata.get("remote_context_id") or ""),
            trace_id=str(task.metadata.get("gateway_trace_id") or ""),
            traceparent=str(task.metadata.get("gateway_traceparent") or ""),
            trace_state=trace_state,
            input_refs=tuple(
                str(item.checkpoint_id) for item in task.input_refs),
            data_scope=contract.scope.systems,
            deadline_at=task.deadline_at,
            idempotency_key=task.idempotency_key,
            callback_url=callback_url,
            update_mode=update_mode,
            communication_contract=requested_contract,
            metadata={
                **dict(task.metadata),
                "delegation_id": contract.delegation_id,
                "contract_hash": contract.contract_hash,
            },
        ))
        if not submission.accepted:
            raise RemoteAgentDispatchError(
                submission.admission.message
                or submission.admission.reason_code,
                admission=submission.admission,
            )
        binding = submission.binding
        if binding is None:
            raise RemoteAgentDispatchError(
                "remote transport 未返回 task binding")
        active_binding: RemoteTaskBinding = binding
        self._bindings[local_task_id] = active_binding
        stream_events = getattr(self.transport, "stream_events", None)
        if update_mode in {
            RemoteTaskUpdateMode.STREAMING,
            RemoteTaskUpdateMode.HYBRID,
        } and callable(stream_events):
            try:
                async for page in stream_events(
                    active_binding,
                    after_sequence=active_binding.event_cursor,
                ):
                    active_binding = page.binding
                    for event in page.events:
                        if self.on_event is not None:
                            self.on_event(event)
                    snapshot = await self.transport.inspect(active_binding)
                    active_binding = snapshot.binding
                    self._snapshots[local_task_id] = snapshot
                    self._notify_state(task, local_task_id, snapshot)
                    if snapshot.terminal:
                        return self._terminal_result(snapshot)
                    if (
                        task.deadline_at is not None
                        and time.time() >= task.deadline_at
                    ):
                        await self.transport.control(
                            active_binding, RemoteTaskControl.CANCEL)
                        raise RemoteAgentDispatchError(
                            "remote task 超过 deadline，已请求取消",
                            snapshot,
                        )
            except RemoteAgentDispatchError:
                raise
            except Exception:
                if update_mode is RemoteTaskUpdateMode.STREAMING:
                    raise
                update_mode = RemoteTaskUpdateMode.POLLING
        try:
            while True:
                page = await self.transport.events(
                    active_binding,
                    after_sequence=active_binding.event_cursor,
                    limit=200,
                )
                active_binding = page.binding
                for event in page.events:
                    if self.on_event is not None:
                        self.on_event(event)
                snapshot = await self.transport.inspect(active_binding)
                self._snapshots[local_task_id] = snapshot
                active_binding = snapshot.binding
                self._notify_state(task, local_task_id, snapshot)
                if snapshot.terminal:
                    return self._terminal_result(snapshot)
                if (
                    RemoteTaskStatus(snapshot.status)
                    is RemoteTaskStatus.INPUT_REQUIRED
                    and self.state_observer is None
                ):
                    raise RemoteAgentDispatchError(
                        "remote agent 需要父任务补充输入或决策",
                        snapshot,
                    )
                if (
                    task.deadline_at is not None
                    and time.time() >= task.deadline_at
                ):
                    cancelled = await self.transport.control(
                        active_binding, RemoteTaskControl.CANCEL)
                    self._snapshots[local_task_id] = cancelled
                    raise RemoteAgentDispatchError(
                        "remote task 超过 deadline，已请求取消",
                        cancelled,
                    )
                await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            try:
                cancelled = await asyncio.shield(self.transport.control(
                    active_binding, RemoteTaskControl.CANCEL))
            except Exception:
                pass
            else:
                self._snapshots[local_task_id] = cancelled
            raise

    def snapshot(self, local_task_id: str) -> Optional[RemoteTaskSnapshot]:
        return self._snapshots.get(str(local_task_id or ""))

    def remote_task_id(self, local_task_id: str) -> str:
        binding = self.binding(local_task_id)
        return binding.remote_task_id if binding is not None else ""

    def binding(self, local_task_id: str) -> RemoteTaskBinding | None:
        return self._bindings.get(str(local_task_id or ""))

    def runtime_projection(
        self,
        local_task_id: str,
    ) -> Optional[RemoteRuntimeTaskProjection]:
        snapshot = self.snapshot(local_task_id)
        return (
            project_remote_runtime_status(snapshot)
            if snapshot is not None else None
        )

    def _notify_state(
        self,
        task: RuntimeTask,
        local_task_id: str,
        snapshot: RemoteTaskSnapshot,
    ) -> None:
        projection = project_remote_runtime_status(snapshot)
        projection_key = (
            RemoteTaskStatus(projection.remote_status),
            RuntimeTaskStatus(projection.runtime_status).value,
        )
        if (
            self.state_observer is not None
            and self._projected_states.get(local_task_id) != projection_key
        ):
            self.state_observer(task, projection)
            self._projected_states[local_task_id] = projection_key

    @staticmethod
    def _terminal_result(snapshot: RemoteTaskSnapshot) -> str:
        status = RemoteTaskStatus(snapshot.status)
        if status is RemoteTaskStatus.COMPLETED:
            result = snapshot.result
            if result is None:
                return snapshot.message
            if result.structured_output:
                return json.dumps(
                    dict(result.structured_output),
                    ensure_ascii=False,
                    sort_keys=True,
                )
            return result.summary or snapshot.message
        error = snapshot.error
        reason = (
            error.message if error is not None
            else snapshot.message or status.value
        )
        raise RemoteAgentDispatchError(
            f"remote agent task {status.value}: {reason}",
            snapshot,
        )


def _trace_state(task: RuntimeTask) -> dict[str, str]:
    raw = task.metadata.get("gateway_trace_state")
    if not isinstance(raw, Mapping):
        return {}
    return {str(key): str(value) for key, value in raw.items()}


def contract_for_remote_task(
    task: RuntimeTask,
    agent_id: str,
) -> DelegationContract:
    """Build the minimum machine-readable contract for a remote route."""
    raw = task.metadata.get("delegation_contract")
    if isinstance(raw, Mapping):
        return DelegationContract.from_mapping(
            raw,
            task_fallback=task.message,
        )
    trace_state = _trace_state(task)
    acceptance = task.application.acceptance
    return DelegationContract(
        objective=task.message,
        parent=DelegationParentContext(
            parent_task_id=task.parent_task_id or task.task_id,
            parent_turn_id=task.turn_id,
            parent_session_id=task.origin_session_id,
            parent_contract_id=(
                task.agent_contract.contract_id
                if task.agent_contract is not None else ""
            ),
            owner="parent",
            budget=task.budget,
            trace_id=str(task.metadata.get("gateway_trace_id") or ""),
            traceparent=str(
                task.metadata.get("gateway_traceparent") or ""),
            trace_state=trace_state,
        ),
        capabilities=DelegationCapabilities(
            definition=agent_id,
            allowed_tools=tuple(task.tool_allowlist or ()),
            permission_mode=str(task.metadata.get("permission_mode") or ""),
        ),
        budget=task.budget,
        acceptance=DelegationAcceptance(
            criteria=acceptance.criteria,
            required_evidence=acceptance.required_evidence,
            require_workspace_match=False,
        ),
        task_text=task.message,
        metadata={
            "remote_agent_id": agent_id,
            "application": task.application.to_dict(),
        },
    )


def remote_task_with_binding(
    task: RuntimeTask,
    binding: object,
) -> RuntimeTask:
    """Attach a content-light remote binding to task metadata."""
    return replace(
        task,
        metadata={
            **dict(task.metadata),
            "remote_task_binding": (
                binding.to_dict()
                if hasattr(binding, "to_dict") else str(binding)
            ),
        },
    )


__all__ = [
    "ContractFactory",
    "EventSink",
    "RemoteAgentDispatchError",
    "RemoteAgentTaskExecutor",
    "StateObserver",
    "contract_for_remote_task",
    "remote_task_with_binding",
]
