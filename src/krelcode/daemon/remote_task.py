"""Daemon-backed implementation of the remote Agent task contract."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Optional

from krelcode.contracts.communication_derivation import negotiate_communication_contract
from ..contracts.delegation import DelegationResult, DelegationStatus
from ..contracts.remote_task import RemoteTaskError, RemoteTaskEvent, RemoteTaskEventPage, RemoteTaskResult, RemoteTaskSnapshot, remote_task_status
from krelcode.contracts.remote_wire import RemoteTaskAdmission, RemoteTaskBackpressureError, RemoteTaskControl, RemoteTaskEventKind, RemoteTaskStatus
from krelcode.contracts.remote_agent import RemoteAgentDescriptor, RemoteTaskBinding, RemoteTaskRequest, RemoteTaskSubmissionReceipt
from .client_agents import DaemonSubagentManager, RemoteAgentHandle


class DaemonRemoteAgentTransport:
    """Expose daemon subagents through protocol-neutral remote task semantics."""

    def __init__(
        self,
        manager: DaemonSubagentManager,
        *,
        protocol: str = "krelcode-daemon",
    ) -> None:
        self.manager = manager
        self.protocol = protocol
        self._bindings: dict[tuple[str, str], RemoteTaskBinding] = {}

    async def describe(self, agent_id: str) -> RemoteAgentDescriptor:
        handle = self.manager.get(agent_id)
        name = handle.definition if handle is not None and handle.definition else agent_id
        return RemoteAgentDescriptor(
            agent_id=agent_id,
            name=name,
            version=(
                handle.remote_agent_version
                if handle is not None else "1"
            ),
            protocol=self.protocol,
            description="Krelcode daemon-backed remote subagent",
            capabilities=(
                "task.submit",
                "task.inspect",
                "task.events",
                "task.pause",
                "task.resume",
                "task.cancel",
                "task.retry",
            ),
            metadata={"daemon_backed": True},
        )

    async def submit(self, request: RemoteTaskRequest) -> RemoteTaskBinding:
        receipt = await self.submit_with_receipt(request)
        if not receipt.accepted or receipt.binding is None:
            raise RuntimeError(
                receipt.admission.message
                or receipt.admission.reason_code
                or "daemon remote task rejected")
        return receipt.binding

    async def submit_with_receipt(
        self,
        request: RemoteTaskRequest,
    ) -> RemoteTaskSubmissionReceipt:
        key = (request.local_task_id, request.agent_id)
        existing = self._bindings.get(key)
        if existing is not None:
            admission = existing.admission or RemoteTaskAdmission(
                accepted=True, reason_code="idempotent_reuse")
            return RemoteTaskSubmissionReceipt(
                accepted=True,
                admission=admission,
                binding=existing,
                metadata={"idempotent_reuse": True},
            )
        try:
            handle = await self.manager.spawn(
                request.contract.task,
                definition=request.contract.capabilities.definition,
                application_request=request.application,
                contract=request.contract,
                parent_context=request.contract.parent,
                local_task_id=request.local_task_id,
            )
        except RemoteTaskBackpressureError as exc:
            return RemoteTaskSubmissionReceipt(
                accepted=False,
                admission=exc.admission,
            )
        descriptor = await self.describe(request.agent_id)
        negotiation = negotiate_communication_contract(
            descriptor.communication_contract,
            request.communication_contract,
            selected_update_mode=str(request.update_mode),
        )
        admission = RemoteTaskAdmission(
            accepted=True,
            reason_code="accepted",
        )
        binding = self._binding_from_handle(handle, request=request)
        binding = replace(
            binding,
            communication_contract=negotiation.effective_contract,
            communication_negotiation=negotiation,
            admission=admission,
        )
        self._bindings[key] = binding
        return RemoteTaskSubmissionReceipt(
            accepted=True,
            admission=admission,
            binding=binding,
        )

    async def inspect(self, binding: RemoteTaskBinding) -> RemoteTaskSnapshot:
        handle = self.manager.get(binding.remote_task_id)
        if handle is None:
            return RemoteTaskSnapshot(
                binding=binding,
                status=RemoteTaskStatus.LOST,
                error=RemoteTaskError(
                    "remote_task_not_found",
                    f"未找到远程任务: {binding.remote_task_id}",
                ),
                updated_at=time.time(),
            )
        return self._snapshot(handle, binding)

    async def events(
        self,
        binding: RemoteTaskBinding,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> RemoteTaskEventPage:
        cursor = max(binding.event_cursor, int(after_sequence))
        try:
            page = self.manager.feed(
                binding.remote_task_id,
                after_sequence=cursor,
                limit=limit,
            )
        except (KeyError, RuntimeError, ValueError):
            return RemoteTaskEventPage(binding=binding)
        events = tuple(
            RemoteTaskEvent(
                remote_task_id=binding.remote_task_id,
                sequence=entry.sequence,
                kind=_event_kind(entry.kind, entry.data),
                status=_event_status(entry.kind, entry.data),
                message=entry.text,
                artifact_refs=_artifact_refs(entry.data),
                error_code=(
                    str(entry.data.get("error_code") or "")
                    if RemoteTaskEventKind(
                        _event_kind(entry.kind, entry.data)
                    ) is RemoteTaskEventKind.ERROR else ""
                ),
                data=entry.data,
                created_at=entry.ts,
            )
            for entry in page.entries
        )
        advanced = binding.advance(
            page.next_sequence,
            updated_at=time.time(),
        )
        self._remember(binding, advanced)
        return RemoteTaskEventPage(
            binding=advanced,
            events=events,
            latest_sequence=page.latest_sequence,
            requested_after_sequence=cursor,
            retained_from_sequence=int(str(
                binding.metadata.get("retained_from_sequence") or 0)),
            has_more=page.next_sequence < page.latest_sequence,
        )

    async def control(
        self,
        binding: RemoteTaskBinding,
        action: RemoteTaskControl | str,
    ) -> RemoteTaskSnapshot:
        control = RemoteTaskControl(action)
        if control is RemoteTaskControl.PAUSE:
            handle = await self.manager.pause(binding.remote_task_id)
        elif control is RemoteTaskControl.RESUME:
            handle = await self.manager.resume(binding.remote_task_id)
        elif control is RemoteTaskControl.RETRY:
            handle = await self.manager.retry(binding.remote_task_id)
        else:
            handle = await self.manager.kill(binding.remote_task_id)
        if control is RemoteTaskControl.RETRY:
            retried = self._binding_from_handle(handle, binding=binding)
            self._remember(binding, retried)
            binding = retried
        return self._snapshot(handle, binding)

    async def wait(
        self,
        binding: RemoteTaskBinding,
        *,
        timeout: Optional[float] = None,
    ) -> RemoteTaskSnapshot:
        handle = await self.manager.wait(
            binding.remote_task_id,
            timeout=timeout,
        )
        return self._snapshot(handle, binding)

    def _binding_from_handle(
        self,
        handle: RemoteAgentHandle,
        *,
        request: Optional[RemoteTaskRequest] = None,
        binding: Optional[RemoteTaskBinding] = None,
    ) -> RemoteTaskBinding:
        if handle.remote_task_binding is not None:
            inherited = handle.remote_task_binding
            if request is not None:
                inherited = replace(
                    inherited,
                    tenant_id=request.tenant_id,
                    principal_id=request.principal_id,
                    session_id=request.session_id,
                    context_id=request.context_id,
                    trace_id=request.trace_id,
                    traceparent=request.traceparent,
                    trace_state=dict(request.trace_state),
                    idempotency_key=request.idempotency_key,
                    update_mode=request.update_mode,
                    callback_url=request.callback_url,
                )
            return inherited.advance(
                handle.latest_sequence,
                updated_at=time.time(),
            )
        local_task_id = (
            request.local_task_id if request is not None
            else handle.local_task_id if handle.local_task_id
            else binding.local_task_id if binding is not None else ""
        )
        if not local_task_id:
            raise ValueError("daemon 远程任务缺少 local_task_id 映射")
        remote_agent_id = (
            handle.remote_agent_id
            or handle.definition
            or (binding.agent_id if binding is not None else "")
            or (request.agent_id if request is not None else "")
            or handle.id
        )
        return RemoteTaskBinding(
            local_task_id=local_task_id,
            remote_task_id=handle.id,
            agent_id=remote_agent_id,
            protocol=handle.remote_protocol or self.protocol,
            tenant_id=request.tenant_id if request is not None else "",
            principal_id=request.principal_id if request is not None else "",
            session_id=request.session_id if request is not None else "",
            context_id=request.context_id if request is not None else "",
            trace_id=request.trace_id if request is not None else "",
            traceparent=request.traceparent if request is not None else "",
            trace_state=(
                dict(request.trace_state) if request is not None else {}),
            idempotency_key=(
                request.idempotency_key if request is not None else ""),
            update_mode=(
                request.update_mode
                if request is not None else "polling"),
            callback_url=request.callback_url if request is not None else "",
            event_cursor=handle.latest_sequence,
        )

    def _snapshot(
        self,
        handle: RemoteAgentHandle,
        binding: RemoteTaskBinding,
    ) -> RemoteTaskSnapshot:
        status = remote_task_status(handle.status)
        result = _remote_result(handle)
        if result is not None and RemoteTaskStatus(result.status) in {
            RemoteTaskStatus.FAILED,
            RemoteTaskStatus.CANCELLED,
            RemoteTaskStatus.REJECTED,
        }:
            status = RemoteTaskStatus(result.status)
        error = (
            RemoteTaskError(
                category=_error_category(handle.status),
                message=handle.error or "远程任务失败",
                retryable=handle.retry_count > 0,
            )
            if status in {
                RemoteTaskStatus.FAILED,
                RemoteTaskStatus.CANCELLED,
                RemoteTaskStatus.REJECTED,
                RemoteTaskStatus.LOST,
            }
            else None
        )
        advanced = binding.advance(
            handle.latest_sequence,
            updated_at=time.time(),
        )
        self._remember(binding, advanced)
        return RemoteTaskSnapshot(
            binding=advanced,
            status=status,
            progress=_progress(status),
            message=(
                handle.result or ""
                if status is RemoteTaskStatus.COMPLETED
                else handle.error or handle.preview()
            ),
            result=result,
            error=error,
            updated_at=handle.finished_at or time.time(),
            metadata={
                "daemon_status": handle.status,
                "definition": handle.definition,
                "turns": handle.turns,
                "retry_count": handle.retry_count,
            },
        )

    def _remember(
        self,
        previous: RemoteTaskBinding,
        current: RemoteTaskBinding,
    ) -> None:
        key = (previous.local_task_id, previous.agent_id)
        self._bindings[key] = current
        self._bindings[(current.local_task_id, current.agent_id)] = current


def _remote_result(handle: RemoteAgentHandle) -> Optional[RemoteTaskResult]:
    if (
        handle.status != "completed"
        and handle.delegation_result is None
    ):
        return None
    if handle.delegation_result is not None:
        return _result_from_delegation(handle.delegation_result)
    return RemoteTaskResult(
        status=RemoteTaskStatus.COMPLETED,
        summary=handle.result or "",
        evidence={"sidechain": str(handle.sidechain_path or "")},
        budget_usage=dict(handle.budget_usage),
    )


def _result_from_delegation(result: DelegationResult) -> RemoteTaskResult:
    status = remote_task_status(DelegationStatus(result.status).value)
    if status is RemoteTaskStatus.UNKNOWN:
        status = (
            RemoteTaskStatus.COMPLETED
            if result.accepted else RemoteTaskStatus.REJECTED
        )
    return RemoteTaskResult(
        status=status,
        summary=result.summary,
        structured_output=dict(result.structured_output),
        artifact_refs=tuple(
            str(item.metadata.get("artifact_ref") or item.id)
            for item in result.evidence
        ),
        evidence={
            "items": [item.to_dict() for item in result.evidence],
            "workspace_version": result.workspace_version.to_dict(),
            "accepted": result.accepted,
            "validation_errors": list(result.validation_errors),
        },
        budget_usage=dict(result.usage),
        contract_hash=result.contract_hash,
        metadata=dict(result.metadata),
    )


def _event_kind(
    kind: str,
    data: dict[str, object],
) -> RemoteTaskEventKind:
    normalized = str(kind or "").lower()
    if normalized in {"error", "tool_failed"} or (
        normalized == "tool_completed" and bool(data.get("is_error"))
    ):
        return RemoteTaskEventKind.ERROR
    if normalized in {"artifact", "artifact_created", "artifact_updated"}:
        return RemoteTaskEventKind.ARTIFACT
    if normalized in {
        "phase", "step_started", "tool_progress", "tool_output",
        "tool_started", "assistant_delta", "thinking_delta",
    }:
        return RemoteTaskEventKind.PROGRESS
    if normalized in {
        "run_started", "run_finished", "run_cancelled",
        "state", "status",
    }:
        return RemoteTaskEventKind.STATUS
    return RemoteTaskEventKind.MESSAGE


def _event_status(
    kind: str,
    data: dict[str, object],
) -> Optional[RemoteTaskStatus]:
    if str(kind) in {"run_started", "step_started"}:
        return RemoteTaskStatus.RUNNING
    if str(kind) == "run_finished":
        return RemoteTaskStatus.COMPLETED
    if str(kind) == "run_cancelled":
        return RemoteTaskStatus.CANCELLED
    raw = data.get("status")
    return remote_task_status(raw) if raw is not None else None


def _artifact_refs(data: dict[str, object]) -> tuple[str, ...]:
    raw = data.get("artifact_refs")
    if isinstance(raw, str):
        return (raw,) if raw else ()
    if isinstance(raw, (list, tuple)):
        return tuple(
            dict.fromkeys(str(item) for item in raw if str(item).strip()))
    artifact = data.get("artifact_id")
    return (str(artifact),) if artifact else ()


def _progress(status: RemoteTaskStatus) -> float:
    if status.terminal:
        return 1.0
    if status in {
        RemoteTaskStatus.RUNNING,
        RemoteTaskStatus.WAITING,
        RemoteTaskStatus.INPUT_REQUIRED,
        RemoteTaskStatus.PAUSED,
    }:
        return 0.5
    return 0.1


def _error_category(status: str) -> str:
    normalized = str(status or "").lower()
    if normalized in {"cancelled", "killed"}:
        return "cancelled"
    if normalized == "lost":
        return "remote_task_lost"
    return "remote_task_failed"


__all__ = ["DaemonRemoteAgentTransport"]
