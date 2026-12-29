"""Runtime executor binding Call, Session and Task identities to one turn."""

from __future__ import annotations

from typing import Optional

from krelcode.contracts.capacity import resolve_scheduling_class
from krelcode.contracts.runtime_task import RuntimeTask, TaskPriority
from krelcode.contracts.runtime_ports import HarnessTurnControlPort, RuntimeContinuationPort, RuntimeTaskExecutorPort


class LoopTurnExecutor(RuntimeTaskExecutorPort):
    """Adapt the semantic Agent turn to a runtime task executor."""

    def __init__(
        self,
        turn: HarnessTurnControlPort,
        continuation: Optional[RuntimeContinuationPort] = None,
        *,
        call_id: str = "",
        session_id: str = "",
        expected_release: object | None = None,
    ) -> None:
        self.turn = turn
        self.continuation = continuation
        self.call_id = call_id
        self.session_id = session_id
        self.expected_release = expected_release

    async def execute(self, task: RuntimeTask) -> str:
        self._validate_expected_release(task)
        self.bind_recovery_context(task)
        try:
            if task.resume_from is not None:
                if self.continuation is None:
                    raise RuntimeError(
                        "Runtime task 要求恢复 checkpoint，但 ContinuationPort 未配置")
                self.continuation.resume(
                    task.resume_from,
                    continuation=task.continuation,
                )
            return await self.turn.run_turn(
                task.message,
                images=list(task.images) or None,
                turn_id=task.turn_id,
                tool_allowlist=(
                    list(task.tool_allowlist)
                    if task.tool_allowlist is not None else None
                ),
                reminder_ids=list(task.reminder_ids) or None,
                application_request=task.application,
                agent_contract=task.agent_contract,
            )
        finally:
            self.clear_recovery_context()

    def bind_recovery_context(self, task: RuntimeTask) -> None:
        self.turn.bind_session(
            self.session_id or task.origin_session_id or None)
        priority = TaskPriority(task.priority)
        scheduling_class = resolve_scheduling_class(
            priority,
            metadata=task.metadata,
            parent_task_id=task.parent_task_id,
        )
        self.turn.bind_call_context(
            self.call_id or task.call_id,
            task_id=task.task_id,
            business_task_id=task.business_task_id,
            runtime_execution_id=task.runtime_execution_id,
            parent_task_id=task.parent_task_id,
            priority=priority.value,
            scheduling_class=scheduling_class.value,
            idempotency_key=task.idempotency_key,
        )
        self.turn.bind_runtime_identity(task.identity)
        self.turn.bind_environment(task.environment)
        self.turn.validate_harness_release(task.harness_release)
        self.turn.validate_sandbox_binding(task.sandbox, task.environment)

    def clear_recovery_context(self) -> None:
        self.turn.bind_call_context("")
        self.turn.bind_environment(None)

    def _validate_expected_release(self, task: RuntimeTask) -> None:
        expected = self.expected_release
        if expected is None:
            return
        pinned = task.harness_release
        for name, label in (
            ("release_id", "Runtime release"),
            ("release_hash", "Runtime release hash"),
            ("release_batch_id", "Release batch"),
        ):
            expected_value = str(getattr(expected, name, "") or "")
            actual_value = str(getattr(pinned, name, "") or "")
            if expected_value and actual_value != expected_value:
                raise RuntimeError(
                    f"{label} 与 Task 固定身份不一致: "
                    f"{actual_value or '(empty)'} != {expected_value}")


__all__ = ["LoopTurnExecutor"]
