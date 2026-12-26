"""External in-progress operations become durable waits."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.decision.agent.turn.tool.wait_executor import WaitRecordExecutor
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.external_state import (
    ExternalObjectObservation,
    ExternalObjectRef,
    ExternalObjectState,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.recovery_actions import TaskRecoveryAction
from krelcode.contracts.side_effects import SideEffectCommitPhase, SideEffectIdempotencyCapability, SideEffectStatus, SideEffectSubmissionCertainty, TaskSideEffectRecord
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.external_state import LocalAuthoritativeQueryRegistry
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.state.storage.wake_store import LocalWakeInbox
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def test_pending_external_operation_parks_and_resumes_task(
    tmp_path: Path,
) -> None:
    class BlockingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(30)
            return "never"

    async def scenario() -> None:
        phase = {"value": ExternalObjectState.RUNNING}

        async def query(
            ref: ExternalObjectRef,
        ) -> ExternalObjectObservation:
            return ExternalObjectObservation(
                ref=ref,
                state=phase["value"],
                authoritative=True,
                poll_after=time.time(),
                deadline_at=time.time() + 60,
                evidence={
                    "provider_receipt_id": "build-42",
                    "provider_receipt_digest": "build-digest",
                },
            )

        registry = LocalAuthoritativeQueryRegistry()
        registry.register("ci", query)
        waits = LocalWaitRecordStore(tmp_path / "waits.json")
        wakes = LocalWakeInbox(tmp_path / "wakes.json")
        task_runtime = LocalTaskRuntime(
            state_path=tmp_path / "runtime" / "tasks.json",
            authoritative_query=registry,
            wait_store=waits,
        )
        blocking = BlockingExecutor()
        task = RuntimeTask(
            task_id="ci-task",
            turn_id="turn-ci",
            message="wait for CI",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="wait for CI",
            ),
            origin_session_id="session-ci",
        )
        handle = task_runtime.submit(task, blocking)
        await blocking.started.wait()
        task_runtime.record_side_effect(
            handle.task_id,
            TaskSideEffectRecord(
                effect_id="effect-ci",
                task_id=handle.task_id,
                kind="external_state",
                resource="build-42",
                status=SideEffectStatus.PENDING,
                idempotency_key="action-build-42",
                idempotency_capability=(
                    SideEffectIdempotencyCapability.REQUEST_KEY),
                idempotency_scope="task:ci-task",
                capability_verified_at=1.0,
                submission_certainty=(
                    SideEffectSubmissionCertainty.UNKNOWN),
                pre_effect_checkpoint_id="ci-pre",
                commit_phase=SideEffectCommitPhase.SUBMITTED,
                external_object_id="build-42",
                external_object_type="build",
                external_system="ci",
                authoritative_query={"operation": "get_build"},
            ),
        )
        await task_runtime.pause(handle.task_id)
        parked = await task_runtime.recover(handle.task_id, blocking)
        assert parked.state.status.value == "waiting"
        assert (
            parked.state.recovery_action.action
            is TaskRecoveryAction.WAIT
        )
        pending = waits.find_pending(task_id=handle.task_id)
        assert len(pending) == 1
        assert pending[0].kind == "external_operation"
        assert pending[0].metadata["external_ref"]["object_id"] == "build-42"

        loop = AgentLoop(
            llm=MockProvider(scripted=["CI完成，继续汇总。"]),
            registry=ToolRegistry([]),
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        agent = AgentRuntime(loop, task_runtime=task_runtime)
        agent.configure_wait_control(
            wait_store=waits,
            wake_inbox=wakes,
        )
        phase["value"] = ExternalObjectState.APPLIED

        executor = WaitRecordExecutor(waits, wakes, agent)
        changed = await executor.run_once(now=time.time() + 1)
        assert pending[0].wait_id in changed
        assert waits.get(pending[0].wait_id).status.value == "resolved"
        assert await task_runtime.wait(handle.task_id) == "CI完成，继续汇总。"
        final = task_runtime.inspect(handle.task_id)
        assert final.status.value == "completed"
        assert final.side_effects[0].status is SideEffectStatus.COMMITTED

    asyncio.run(scenario())
