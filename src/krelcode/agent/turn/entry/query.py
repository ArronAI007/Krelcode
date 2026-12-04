"""查询引擎事件协议：把一次 Harness turn 包装为有序 SessionEvent 流。

Task scheduling, leases and physical cancellation belong to a
``RuntimeTaskRuntimePort``.  This module only adapts the runtime handle to the
stable query event protocol consumed by REPL/headless/SDK.
"""


import asyncio
from dataclasses import dataclass, fields, is_dataclass
from itertools import count
import time
import uuid
from typing import AsyncIterator, Callable, Mapping, Optional

from krelcode.core.events import LLMStreamDelta, LLMThinkingDelta, ToolOutputDelta, ToolProgress
from krelcode.core.events import AgentEvent
from krelcode.core.messages import ImageRef
from krelcode.core.session_events import SessionEvent, as_session_event_payload
from krelcode.contracts.application import (
    ApplicationRequest,
    ApplicationRequestFactory,
)
from krelcode.contracts.agent import AgentContract, AgentContractFactory
from krelcode.contracts.environment import EnvironmentInstance
from krelcode.contracts.runtime_task import RuntimeRetryPolicy
from krelcode.contracts.identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import HarnessTurnControlPort, RuntimeTaskHandle, RuntimeTaskRuntimePort, RuntimeContinuationPort
from krelcode.contracts.call import CallContext
from krelcode.contracts.task_lifecycle import TaskCancelMode
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.agent.turn.entry.loop import AgentLoop
from krelcode.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.agent.turn.entry.runtime_adapter import as_turn_control
from krelcode.agent.turn.entry.query_session import DetachControl, QuerySession


QueryEvent = SessionEvent


@dataclass(frozen=True)
class _QueryEnd:
    cancelled: bool = False
    error: Optional[BaseException] = None




# re-exported from .inline_runtime (public surface preserved)
from .inline_runtime import (
    _InlineRuntimeHandle as _InlineRuntimeHandle,
    _InlineTaskRuntime as _InlineTaskRuntime,
)



class QueryEngine:
    """创建带 turn id、sequence 和完成/异常传播的查询会话。"""

    def __init__(
        self,
        loop: AgentLoop | HarnessTurnControlPort,
        *,
        queue_size: int = 256,
        task_runtime: Optional[RuntimeTaskRuntimePort] = None,
        require_application_request: bool = False,
        runtime_identity: Optional[RuntimeIdentity] = None,
        harness_release: Optional[HarnessReleaseIdentity] = None,
        retry_policy: Optional[RuntimeRetryPolicy] = None,
        sandbox_binding: Optional[RuntimeSandboxBinding] = None,
        continuation: Optional[RuntimeContinuationPort] = None,
        recover_validator: Optional[Callable[..., None]] = None,
    ) -> None:
        self.turn = as_turn_control(loop)
        if queue_size < 1:
            raise ValueError("QueryEvent 队列容量必须大于 0")
        self.queue_size = queue_size
        self._counter = count(1)
        self._task_runtime = task_runtime or _InlineTaskRuntime()
        self.require_application_request = require_application_request
        self.runtime_identity = runtime_identity or RuntimeIdentity()
        self.harness_release = harness_release or HarnessReleaseIdentity()
        self.retry_policy = retry_policy or RuntimeRetryPolicy()
        self.sandbox_binding = sandbox_binding or RuntimeSandboxBinding()
        self.continuation = continuation
        self.recover_validator = recover_validator

    def start(
        self,
        user_input: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        runtime_execution_id: str = "",
        parent_task_id: str = "",
        session_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> QuerySession:
        turn_id = f"turn-{next(self._counter)}"
        if (
            application_request is None
            and agent_contract is None
            and self.require_application_request
        ):
            raise ValueError(
                "生产 QueryEngine 必须显式提供 ApplicationRequest "
                "或 AgentContract")
        if (
            agent_contract is not None
            and application_request is not None
            and agent_contract.intent != application_request
        ):
            raise ValueError(
                "ApplicationRequest 与 AgentContract.intent 不一致")
        resolved_application = (
            agent_contract.intent if agent_contract is not None
            else application_request
        ) or ApplicationRequestFactory.from_input_source(
            "headless",
            goal=user_input or "[image attachment]",
        )
        resolved_contract = agent_contract or AgentContractFactory.from_application(
            resolved_application,
            principal=self.runtime_identity,
            harness_release=self.harness_release,
            sandbox=self.sandbox_binding,
            tool_allowlist=tool_allowlist,
        )
        input_errors = resolved_contract.validate_inputs(
            user_input, tuple(images or ()))
        if input_errors:
            raise ValueError("AgentContract 输入校验失败: " + "; ".join(input_errors))
        resolved_tool_allowlist = (
            tuple(tool_allowlist)
            if tool_allowlist is not None
            else resolved_contract.authority.allowed_tools
        )
        resolved_business_task_id = str(task_id or "").strip()
        resolved_runtime_execution_id = (
            str(runtime_execution_id or "").strip()
            or resolved_business_task_id
            or f"execution-{uuid.uuid4().hex[:16]}"
        )
        resolved_call_id = (
            str(call_id or idempotency_key).strip()
            or f"call-{uuid.uuid4().hex[:16]}"
        )
        call_context = CallContext(
            call_id=resolved_call_id,
            session_id=session_id,
            task_id=resolved_runtime_execution_id,
            principal=resolved_contract.principal,
            channel=resolved_application.trigger.value,
            metadata={"entrypoint": resolved_application.trigger.value},
        )
        runtime_task = RuntimeTask(
            turn_id=turn_id,
            message=user_input,
            application=resolved_application,
            images=tuple(images or ()),
            tool_allowlist=resolved_tool_allowlist,
            reminder_ids=tuple(reminder_ids or ()),
            identity=resolved_contract.principal,
            harness_release=resolved_contract.harness_release,
            retry_policy=self.retry_policy,
            sandbox=resolved_contract.sandbox,
            metadata={
                "agent_contract_id": resolved_contract.contract_id,
                "release_pinned_at": time.time(),
                "release_batch_id": (
                    self.harness_release.release_batch_id),
                "release_stage": self.harness_release.release_stage,
            },
            agent_contract=resolved_contract,
            task_id=resolved_runtime_execution_id,
            business_task_id=resolved_business_task_id,
            runtime_execution_id=resolved_runtime_execution_id,
            parent_task_id=parent_task_id,
            origin_session_id=session_id,
            call_id=resolved_call_id,
            idempotency_key=idempotency_key,
            creator=resolved_contract.principal.principal_id,
            continuation=continuation,
            cancel_mode=cancel_mode,
            environment=environment,
            environment_template_id=str(
                environment.metadata.get("template_id")
                if environment is not None else ""),
            environment_template_version=str(
                environment.metadata.get("template_version")
                if environment is not None else ""),
            environment_template_digest=str(
                environment.metadata.get("template_digest")
                if environment is not None else ""),
            dependency_lock_digest=str(
                environment.metadata.get("dependency_lock_digest")
                if environment is not None else ""),
            base_snapshot_id=str(
                environment.metadata.get("base_snapshot_id")
                if environment is not None else ""),
            reset_generation=int(str(
                environment.metadata.get("reset_generation", 0)
                if environment is not None else 0)),
        )
        queue: asyncio.Queue[QueryEvent | _QueryEnd] = asyncio.Queue(
            maxsize=self.queue_size)
        sequence = count()
        marker_tasks: list[asyncio.Task[None]] = []
        detach_control = DetachControl()
        task_id_ref: list[str] = [resolved_runtime_execution_id]
        business_task_id_ref: list[str] = [resolved_business_task_id]
        runtime_execution_id_ref: list[str] = [
            resolved_runtime_execution_id]
        parent_task_id_ref: list[str] = [parent_task_id]
        pending_journal: list[tuple[int, QueryEvent]] = []

        def journal_event(task_id: str, item: QueryEvent) -> None:
            if isinstance(item.event, (
                LLMStreamDelta, LLMThinkingDelta, ToolOutputDelta,
            )):
                return
            payload = {
                "session_event": _jsonable(item.event),
                "session_id": item.session_id,
                "call_id": item.call_id,
                "business_task_id": item.business_task_id,
                "runtime_execution_id": item.runtime_execution_id,
                "timestamp": item.timestamp,
            }
            if isinstance(item.event, ToolProgress):
                self._task_runtime.record_progress(
                    task_id,
                    payload,
                    event_type=item.event_type,
                    key=item.call_id or item.event_type,
                )
                return
            self._task_runtime.record_event(
                task_id, payload, event_type=item.event_type)

        async def on_event(event: AgentEvent) -> None:
            # 有界队列形成对 AgentLoop 的真实背压：renderer/消费者跟不上时，
            # 查询推进层不会继续无限产生事件并吞掉内存。
            item = QueryEvent(
                turn_id=turn_id,
                sequence=next(sequence),
                event=as_session_event_payload(event),
                task_id=(
                    task_id_ref[0] if task_id_ref else ""),
                business_task_id=(
                    business_task_id_ref[0]
                    if business_task_id_ref else ""),
                runtime_execution_id=(
                    runtime_execution_id_ref[0]
                    if runtime_execution_id_ref else ""),
                parent_task_id=(
                    parent_task_id_ref[0]
                    if parent_task_id_ref else ""),
                session_id=(
                    str(getattr(event, "session_id", "") or "")
                    or session_id),
                call_id=call_context.call_id,
            )
            if task_id_ref:
                journal_event(task_id_ref[0], item)
            else:
                pending_journal.append((item.sequence, item))
            if not detach_control.detached:
                await queue.put(item)

        # 先订阅再启动 task，确保 RunStarted 不会丢失。
        unsubscribe: Callable[[], None] = self.turn.bus.subscribe(on_event)
        handle = self._task_runtime.submit(
            runtime_task,
            LoopTurnExecutor(
                self.turn,
                self.continuation,
                expected_release=self.harness_release,
            ),
        )
        task_id_ref[0] = handle.task_id
        business_task_id_ref[0] = handle.state.business_task_id
        runtime_execution_id_ref[0] = (
            handle.state.runtime_execution_id or handle.task_id)
        parent_task_id_ref[0] = handle.state.parent_task_id
        for _sequence, pending in pending_journal:
            journal_event(handle.task_id, pending)
        pending_journal.clear()
        task = asyncio.create_task(handle.wait())

        def on_done(finished: asyncio.Task[str]) -> None:
            try:
                unsubscribe()
            except Exception:
                pass
            if finished.cancelled():
                end = _QueryEnd(cancelled=True)
            else:
                end = _QueryEnd(error=finished.exception())
            # done callback 不能 await。单独排队结束标记；它严格排在所有已
            # 产生事件之后，消费者由此先 drain 再传播取消/异常。
            try:
                marker_tasks.append(asyncio.create_task(queue.put(end)))
            except RuntimeError:
                pass  # 事件循环已关闭

        task.add_done_callback(on_done)
        events = self._iter_events(
            queue, handle, task, marker_tasks, detach_control)
        session = QuerySession(
            handle=handle,
            task=task,
            events=events,
            detach_control=detach_control,
            read_events=lambda after, limit: self._task_runtime.read_events(
                handle.task_id,
                after_sequence=after,
                limit=limit,
            ),
            attach=self._task_runtime.attach,
            call_context=call_context,
        )
        return session

    async def recover(
        self,
        task_id: str,
        *,
        detach: bool = True,
        session_id: str = "",
    ) -> QuerySession:
        """Recover one interrupted/paused task and journal its new events."""
        if self.recover_validator is not None:
            self.recover_validator(
                task_id=task_id,
                session_id=session_id,
                runtime_execution_id="",
            )
        recovered_call = CallContext(
            call_id=f"call-recover-{uuid.uuid4().hex[:16]}",
            session_id=session_id,
            task_id=task_id,
            principal=self.runtime_identity,
            channel="recover",
        )
        handle = await self._task_runtime.recover(
            task_id,
            LoopTurnExecutor(
                self.turn,
                self.continuation,
                call_id=recovered_call.call_id,
                session_id=session_id,
                expected_release=self.harness_release,
            ),
        )
        queue: asyncio.Queue[QueryEvent | _QueryEnd] = asyncio.Queue(
            maxsize=self.queue_size)
        detach_control = DetachControl()
        detach_control.detached = bool(detach)
        sequence = count()
        marker_tasks: list[asyncio.Task[None]] = []

        async def on_event(event: AgentEvent) -> None:
            item = QueryEvent(
                turn_id=handle.turn_id,
                sequence=next(sequence),
                event=as_session_event_payload(event),
                task_id=handle.task_id,
                business_task_id=handle.state.business_task_id,
                runtime_execution_id=(
                    handle.state.runtime_execution_id or handle.task_id),
                parent_task_id=handle.state.parent_task_id,
                session_id=session_id,
                call_id=recovered_call.call_id,
            )
            if not isinstance(item.event, (
                LLMStreamDelta, LLMThinkingDelta, ToolOutputDelta,
            )):
                payload = {
                    "session_event": _jsonable(item.event),
                    "session_id": item.session_id,
                    "call_id": item.call_id,
                    "business_task_id": item.business_task_id,
                    "runtime_execution_id": item.runtime_execution_id,
                    "timestamp": item.timestamp,
                }
                if isinstance(item.event, ToolProgress):
                    self._task_runtime.record_progress(
                        handle.task_id,
                        payload,
                        event_type=item.event_type,
                        key=item.call_id or item.event_type,
                    )
                else:
                    self._task_runtime.record_event(
                        handle.task_id,
                        payload,
                        event_type=item.event_type,
                    )
            if not detach_control.detached:
                await queue.put(item)

        unsubscribe = self.turn.bus.subscribe(on_event)
        task = asyncio.create_task(handle.wait())

        def on_done(finished: asyncio.Task[str]) -> None:
            try:
                unsubscribe()
            except Exception:
                pass
            end = (
                _QueryEnd(cancelled=True) if finished.cancelled()
                else _QueryEnd(error=finished.exception())
            )
            try:
                marker_tasks.append(asyncio.create_task(queue.put(end)))
            except RuntimeError:
                pass

        task.add_done_callback(on_done)
        events = self._iter_events(
            queue, handle, task, marker_tasks, detach_control)
        return QuerySession(
            handle=handle,
            task=task,
            events=events,
            detach_control=detach_control,
            read_events=lambda after, limit: self._task_runtime.read_events(
                handle.task_id,
                after_sequence=after,
                limit=limit,
            ),
            attach=self._task_runtime.attach,
            call_context=recovered_call,
        )

    async def _iter_events(
        self,
        queue: asyncio.Queue[QueryEvent | _QueryEnd],
        handle: RuntimeTaskHandle,
        task: asyncio.Task[str],
        marker_tasks: list[asyncio.Task[None]],
        detach_control: DetachControl,
    ) -> AsyncIterator[QueryEvent]:
        try:
            while True:
                item = await queue.get()
                if isinstance(item, _QueryEnd):
                    if item.error is not None:
                        raise item.error
                    return
                yield item
        finally:
            if not task.done() and not detach_control.detached:
                await handle.cancel()
                await asyncio.gather(task, return_exceptions=True)
            for marker in marker_tasks:
                if not marker.done():
                    marker.cancel()
            if marker_tasks:
                await asyncio.gather(*marker_tasks, return_exceptions=True)


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {
            str(key): _jsonable(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


__all__ = ["QueryEngine", "QueryEvent", "QuerySession"]
