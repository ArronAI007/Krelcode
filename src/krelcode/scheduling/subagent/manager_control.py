"""Subagent lifecycle state, interaction, retry and waiting controls."""

from __future__ import annotations

import asyncio
import time
import uuid
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.delegation import DelegationKind, DelegationResult, DelegationStatus
from krelcode.core.events import ErrorOccurred, EventBus, RunCancelled, RunFinished, SubagentFeedUpdated, SubagentFinished, SubagentStateChanged, ToolCallCompleted
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import ContextAssembled, ContextCheckpointCreated
from krelcode.core.messages import sanitize_history
from .contracts import (
    STATUS_KILLED,
    STATUS_PAUSED,
    STATUS_RUNNING,
)
from .execution import run_handle
from .feed import AgentFeedEntry
from .feed_projection import project_feed_event as _feed_event
from .limits import AgentQuota, agent_quota_for
from .models import INTERRUPT_MARKER, AgentHandle
from .worktrees import SubagentWorktreeManager
from krelcode.contracts.orchestration_limiter import OrchestrationLimiterPort


class SubagentControlMixin:
    """Control-plane behavior mixed into :class:`SubagentManager`."""

    bus: EventBus
    worktrees: SubagentWorktreeManager
    _handles: Dict[str, AgentHandle]
    _spawn_slots: asyncio.Semaphore
    orchestration_limiter: OrchestrationLimiterPort | None
    default_agent_quota: AgentQuota
    agent_quotas: dict[str, AgentQuota]
    _agent_semaphores: dict[str, asyncio.Semaphore]

    async def _acquire_slots(self, handle: AgentHandle) -> None:
        """拿并发槽与编排槽；后者失败要归还前者，避免槽位泄漏。"""
        if getattr(handle, "inline", False):
            # inline 子代理由 workflow 节点 RuntimeTask 自身占槽并直接复用其
            # 执行上下文，不再向全局编排上限申领子代理槽（否则总上限受限时会死锁）
            return
        await self._acquire_agent_slot(handle)
        if getattr(self, "runtime_task_port", None) is None:
            # 有运行时编排时由它排队；这里再加一道信号量会让"单一上限"失效。
            await self._spawn_slots.acquire()
            handle.global_slot_acquired = True
        limiter = self.orchestration_limiter
        if limiter is None:
            return
        try:
            await limiter.acquire_subagent()
            handle.orchestration_slot_acquired = True
        except Exception:
            self._release_slots(handle)
            raise

    async def _acquire_agent_slot(self, handle: AgentHandle) -> None:
        quotas = getattr(self, "agent_quotas", {})
        default = getattr(self, "default_agent_quota", AgentQuota())
        definition = str(getattr(handle, "definition", "") or "")
        quota = agent_quota_for(definition, quotas, default)
        if quota.max_concurrent <= 0:
            return
        key = definition
        semaphores = getattr(self, "_agent_semaphores", None)
        if semaphores is None:
            semaphores = {}
            setattr(self, "_agent_semaphores", semaphores)
        semaphore = semaphores.get(key)
        if semaphore is None:
            semaphore = asyncio.Semaphore(quota.max_concurrent)
            semaphores[key] = semaphore
        await semaphore.acquire()
        handle.agent_slot_acquired = True

    def _release_slots(self, handle: AgentHandle) -> None:
        """归还编排槽与并发槽（两个槽要么都拿到，要么都没拿）。"""
        if getattr(handle, "agent_slot_acquired", False):
            semaphores = getattr(self, "_agent_semaphores", {})
            semaphore = semaphores.get(
                str(getattr(handle, "definition", "") or ""))
            if semaphore is not None:
                semaphore.release()
            handle.agent_slot_acquired = False
        if handle.orchestration_slot_acquired:
            limiter = self.orchestration_limiter
            if limiter is not None:
                limiter.release_subagent()
            handle.orchestration_slot_acquired = False
        if handle.global_slot_acquired:
            self._spawn_slots.release()
            handle.global_slot_acquired = False

    async def spawn(self, *args: Any, **kwargs: Any) -> AgentHandle:
        raise NotImplementedError

    def _require_handle(self, agent_id: str) -> AgentHandle:
        raise NotImplementedError

    async def _on_child_event(
        self,
        handle: AgentHandle,
        event: AgentEvent,
    ) -> None:
        if isinstance(event, ContextAssembled):
            ledger = handle.loop.runtime_state.context.last_context_cache_ledger
            if (
                ledger is not None
                and ledger.complete_request_hash
                and ledger.complete_request_hash != handle.cache_ledger_hash
            ):
                handle.cache_ledger_hash = ledger.complete_request_hash
                if handle.sidechain is not None:
                    handle.sidechain.write({
                        "type": "context_cache_ledger",
                        "ledger": ledger.as_dict(),
                    })
        if isinstance(event, ContextCheckpointCreated):
            handle.context_checkpoint_id = event.checkpoint_id
            if handle.sidechain is not None:
                handle.sidechain.write({
                    "type": "context_checkpoint",
                    "checkpoint_id": event.checkpoint_id,
                    "turn_id": event.turn_id,
                    "phase": event.phase,
                    "history_hash": event.history_hash,
                })
        if handle.feed is None:
            return
        now = time.time()
        if isinstance(event, (ToolCallCompleted, RunFinished, RunCancelled,
                              ErrorOccurred)):
            await self._publish_feed_entries(handle, handle.feed.flush_all(ts=now))
        mapped = _feed_event(event)
        if mapped is None:
            return
        kind, text, data = mapped
        entry = handle.feed.add(kind, text, ts=now, data=data)
        if entry is not None:
            await self._publish_feed_entries(handle, (entry,))

    async def _publish_feed_entries(
        self,
        handle: AgentHandle,
        entries: Iterable[AgentFeedEntry],
    ) -> None:
        for entry in entries:
            if handle.sidechain is not None:
                handle.sidechain.append_feed(entry)
            await self.bus.emit(SubagentFeedUpdated(
                handle.id, entry.sequence, entry.kind, entry.text, entry.data))

    async def _set_state(
        self,
        handle: AgentHandle,
        status: str,
        reason: str = "",
    ) -> None:
        if handle.status == status:
            return
        handle.status = status
        if (
            status in {"completed", "failed", "cancelled", "killed"}
            and handle.delegation_relation is not None
            and DelegationKind(handle.delegation_relation.kind)
            is DelegationKind.HANDOFF
        ):
            handle.responsibility_owner = (
                handle.delegation_relation.from_owner)
        if handle.sidechain is not None:
            handle.sidechain.append_state(
                status, reason=reason, turns=handle.turns,
                result=handle.result, error=handle.error)
        await self.bus.emit(SubagentStateChanged(
            handle.id,
            status,
            reason,
            delegation_id=(
                handle.delegation_contract.delegation_id
                if handle.delegation_contract is not None else ""),
            responsibility_owner=handle.responsibility_owner,
        ))

    async def _emit_finished(self, handle: AgentHandle) -> None:
        if handle.sidechain is not None:
            handle.sidechain.append_history(handle.loop.history, turn=handle.turns)
        await self.bus.emit(SubagentFinished(
            handle.id,
            handle.status,
            handle.preview(),
            delegation_id=(
                handle.delegation_contract.delegation_id
                if handle.delegation_contract is not None else ""),
            accepted=bool(
                handle.delegation_result is not None
                and handle.delegation_result.accepted),
            responsibility_owner=handle.responsibility_owner,
        ))

    async def _finalize_worktree(self, handle: AgentHandle) -> None:
        await self.worktrees.finalize(handle)

    async def _run(self, handle: AgentHandle, message: str) -> None:
        try:
            await run_handle(self, handle, message)
        finally:
            self._release_slots(handle)

    def get(self, agent_id: str) -> Optional[AgentHandle]:
        return self._handles.get(agent_id)

    def is_running(self, handle: AgentHandle) -> bool:
        return handle.task_obj is not None and not handle.task_obj.done()

    async def send_input(
        self,
        agent_id: str,
        message: str,
        interrupt: bool = False,
        *,
        application_request: Optional[ApplicationRequest] = None,
    ) -> Tuple[AgentHandle, str]:
        handle = self._require_handle(agent_id)
        message_id = f"msg-{uuid.uuid4().hex[:12]}"
        handle.last_input_message_id = message_id
        handle.last_input_ack_at = time.time()
        if handle.status == STATUS_KILLED:
            raise RuntimeError(f"子代理 {agent_id} 已被终止，不能追加任务")
        if not self.is_running(handle):
            handle.kill_requested = False
            handle.task = message
            handle.application_request = application_request
            handle.status = STATUS_RUNNING
            handle.result = None
            handle.error = None
            handle.delegation_result = None
            handle.finished_at = 0.0
            if handle.sidechain is not None:
                handle.sidechain.append_message("user", message, source="input")
            handle.last_input_status = "started"
            handle.task_obj = asyncio.create_task(self._run(handle, message))
            return handle, "started"
        if not interrupt:
            handle.queue.append(message)
            handle.queued_application_requests.append(application_request)
            if handle.sidechain is not None:
                handle.sidechain.append_message("user", message, source="queued")
            handle.last_input_status = "queued"
            return handle, "queued"
        if handle.control.paused:
            handle.control.resume()
        running_task = handle.task_obj
        if running_task is None:
            raise RuntimeError(f"子代理 {agent_id} 缺少运行任务")
        running_task.cancel()
        await asyncio.gather(running_task, return_exceptions=True)
        sanitize_history(handle.loop.history)
        if handle.loop.history and handle.loop.history[-1].role == "user":
            first = ((handle.loop.history[-1].content or "")
                     + INTERRUPT_MARKER + message)
            handle.loop.history.pop()
        else:
            first = message
        handle.kill_requested = False
        handle.task = message
        handle.application_request = application_request
        handle.status = STATUS_RUNNING
        handle.result = None
        handle.error = None
        handle.delegation_result = None
        handle.finished_at = 0.0
        if handle.sidechain is not None:
            handle.sidechain.append_message("user", message, source="interrupt")
        handle.last_input_status = "interrupted"
        handle.task_obj = asyncio.create_task(self._run(handle, first))
        return handle, "interrupted"

    async def retry(
        self,
        agent_id: str,
        *,
        definition: str = "",
    ) -> AgentHandle:
        handle = self._require_handle(agent_id)
        if self.is_running(handle):
            raise RuntimeError(f"子代理 {agent_id} 仍在运行，不能重试")
        contract = handle.delegation_contract
        if contract is None:
            raise RuntimeError(f"子代理 {agent_id} 缺少 DelegationContract")
        if handle.retry_count >= contract.retry_policy.max_retries:
            raise RuntimeError(f"子代理 {agent_id} 重试预算已耗尽")
        requested_definition = str(definition or "").strip()
        if (
            requested_definition
            and requested_definition != contract.capabilities.definition
        ):
            reassigned = contract.with_retry_assignment(requested_definition)
            replacement = await self.spawn(
                reassigned.task,
                contract=reassigned,
                parent_context=reassigned.parent,
            )
            replacement.retry_count = handle.retry_count + 1
            return replacement
        await self._acquire_slots(handle)
        handle.retry_count += 1
        handle.kill_requested = False
        handle.result = None
        handle.error = None
        handle.delegation_result = None
        handle.finished_at = 0.0
        handle.status = STATUS_RUNNING
        if handle.sidechain is not None:
            handle.sidechain.append_state(
                STATUS_RUNNING,
                reason=f"retry:{handle.retry_count}",
                turns=handle.turns,
            )
        handle.task_obj = asyncio.create_task(self._run(handle, handle.task))
        return handle

    async def record_delegation_result(
        self,
        handle: AgentHandle,
        result: DelegationResult,
    ) -> None:
        handle.delegation_result = result
        if handle.sidechain is not None:
            handle.sidechain.write({
                "type": "delegation_result",
                "result": result.to_dict(),
            })
        await self.bus.emit(SubagentStateChanged(
            handle.id,
            DelegationStatus(result.status).value,
            (
                "delegation accepted"
                if result.accepted else
                "delegation rejected: " + ", ".join(result.validation_errors)
            ),
            delegation_id=result.delegation_id,
            responsibility_owner=handle.responsibility_owner,
        ))

    async def pause(self, agent_id: str) -> AgentHandle:
        handle = self._require_handle(agent_id)
        if not self.is_running(handle):
            raise ValueError(f"子代理 {agent_id} 当前未运行，无法暂停")
        if handle.control.pause():
            await self._set_state(handle, STATUS_PAUSED, "用户暂停")
        return handle

    async def resume(self, agent_id: str) -> AgentHandle:
        handle = self._require_handle(agent_id)
        if not handle.control.paused:
            raise ValueError(f"子代理 {agent_id} 当前未暂停")
        handle.control.resume()
        await self._set_state(handle, STATUS_RUNNING, "用户恢复")
        return handle

    async def kill(self, agent_id: str) -> AgentHandle:
        handle = self._require_handle(agent_id)
        if not self.is_running(handle):
            raise ValueError(f"子代理 {agent_id} 当前未运行，无法终止")
        handle.kill_requested = True
        handle.control.resume()
        await self._set_state(handle, STATUS_KILLED, "用户终止")
        await self._cancel_orchestrated(handle)
        if handle.worktree is not None:
            await self.worktrees.finalize(handle)
            await self.worktrees.remove(handle)
        return handle

    async def _cancel_orchestrated(self, handle: "AgentHandle") -> None:
        """编排模式下由运行时负责取消；否则取消本地任务（唯一收尾路径）。"""
        port = getattr(self, "runtime_task_port", None)
        if port is not None and handle.runtime_task_id:
            # 运行时取消会级联/落终态；这里只等它把生命周期收口。
            await port.cancel(handle.runtime_task_id)
            task = handle.task_obj
            if task is not None and not task.done():
                await asyncio.gather(task, return_exceptions=True)
            return
        task = handle.task_obj
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def wait(
        self,
        agent_id: str,
        timeout: Optional[float] = None,
    ) -> AgentHandle:
        handle = self._require_handle(agent_id)
        await self._wait_handles([handle], timeout)
        return handle

    async def wait_many(
        self,
        agent_ids: List[str],
        timeout: Optional[float] = None,
    ) -> List[AgentHandle]:
        handles = [self._require_handle(agent_id) for agent_id in agent_ids]
        await self._wait_handles(handles, timeout)
        return handles

    @staticmethod
    async def _wait_handles(
        handles: List[AgentHandle],
        timeout: Optional[float],
    ) -> None:
        tasks = [
            handle.task_obj for handle in handles
            if handle.task_obj is not None and not handle.task_obj.done()
        ]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)


__all__ = ["SubagentControlMixin"]
