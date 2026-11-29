"""Environment-bound query startup and completion bookkeeping."""

from __future__ import annotations

import asyncio
import uuid
from typing import Optional, Protocol

from ...contracts.agent import AgentContract
from ...contracts.application import ApplicationRequest
from ...contracts.environment import EnvironmentInstance
from ...contracts.environment_runtime import (
    EnvironmentLease,
    EnvironmentLifecyclePort,
    EnvironmentLoadProfile,
)
from ...contracts.runtime import RuntimeSandboxBinding
from ...contracts.task_lifecycle import TaskCancelMode, TaskContinuation
from ...core.messages import ImageRef
from .query import QuerySession


class EnvironmentQueryHost(Protocol):
    environment_lifecycle: Optional[EnvironmentLifecyclePort]
    sandbox_binding: Optional[RuntimeSandboxBinding]
    _session_id: str
    _control_tasks: set[asyncio.Task[object]]
    last_close_errors: tuple[str, ...]

    def start_query(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        parent_task_id: str = "",
        session_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> QuerySession: ...

    async def _finish_environment_lease(
        self,
        lease: EnvironmentLease,
        success: bool,
    ) -> None: ...


class EnvironmentQueryMixin:
    async def start_query_with_environment(
        self: EnvironmentQueryHost,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        parent_task_id: str = "",
        session_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
    ) -> QuerySession:
        contract = (
            self.sandbox_binding.environment
            if self.sandbox_binding is not None else None
        )
        if self.environment_lifecycle is None or contract is None:
            return self.start_query(
                message,
                images=images,
                tool_allowlist=tool_allowlist,
                reminder_ids=reminder_ids,
                application_request=application_request,
                agent_contract=agent_contract,
                task_id=task_id,
                parent_task_id=parent_task_id,
                session_id=session_id,
                idempotency_key=idempotency_key,
                call_id=call_id,
                continuation=continuation,
                cancel_mode=cancel_mode,
            )
        resolved_task_id = task_id or f"task-{uuid.uuid4().hex[:16]}"
        lease = await self.environment_lifecycle.start(
            contract,
            task_id=resolved_task_id,
            session_id=session_id or self._session_id,
            load_profile=EnvironmentLoadProfile.LONG_RUNNING,
        )
        try:
            query = self.start_query(
                message,
                images=images,
                tool_allowlist=tool_allowlist,
                reminder_ids=reminder_ids,
                application_request=application_request,
                agent_contract=agent_contract,
                task_id=resolved_task_id,
                parent_task_id=parent_task_id,
                session_id=session_id,
                idempotency_key=idempotency_key,
                call_id=call_id,
                continuation=continuation,
                cancel_mode=cancel_mode,
                environment=lease.instance,
            )
        except Exception:
            await self.environment_lifecycle.finish(
                lease, success=False, actor="runtime")
            raise

        def finish_environment(finished: asyncio.Task[str]) -> None:
            success = (
                not finished.cancelled()
                and finished.exception() is None
            )
            task = asyncio.create_task(self._finish_environment_lease(
                lease, success))
            self._control_tasks.add(task)
            task.add_done_callback(self._control_tasks.discard)

        query.task.add_done_callback(finish_environment)
        return query

    async def _finish_environment_lease(
        self: EnvironmentQueryHost,
        lease: EnvironmentLease,
        success: bool,
    ) -> None:
        if self.environment_lifecycle is None:
            return
        try:
            await self.environment_lifecycle.finish(
                lease,
                success=success,
                actor="runtime",
            )
        except Exception as exc:
            self.last_close_errors = (
                *self.last_close_errors,
                f"environment lifecycle: {type(exc).__name__}: {exc}",
            )


__all__ = ["EnvironmentQueryHost", "EnvironmentQueryMixin"]
