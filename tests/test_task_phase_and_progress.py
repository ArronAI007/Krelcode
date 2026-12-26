"""Optional Task phases and restricted lossy progress commits."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.core.messages import Message, ToolCall
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_phase import (
    TaskPhaseDescriptor,
    TaskPhaseStatus,
)
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.task_phase import TaskPhaseHandlerRegistry
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.execution.tools.registry import ToolRegistry


class ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.task_id}"


def _task(
    task_id: str,
    phase: TaskPhaseDescriptor | None = None,
) -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        origin_session_id="session-1",
        turn_id=f"turn-{task_id}",
        message=task_id,
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal=task_id,
        ),
        phase=phase,
    )


def test_task_phase_persists_and_handler_resolves_by_kind_version(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        phase = TaskPhaseDescriptor(
            kind="repair-pipeline",
            version=1,
            phase="inspect",
            status=TaskPhaseStatus.RUNNING,
            session_id="session-1",
            input={"files": ["src/a.py"]},
        )
        state_path = tmp_path / "runtime" / "tasks.json"
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(
            _task("phase-task", phase),
            ImmediateExecutor(),
        )
        await handle.wait()
        verified = runtime.record_task_phase(
            handle.task_id,
            phase.advance(
                phase="verify",
                status=TaskPhaseStatus.COMPLETING,
                checkpoint={"tests": ["pytest"]},
            ),
        )
        assert verified.phase is not None
        assert verified.phase.phase == "verify"

        restarted = LocalTaskRuntime(state_path=state_path)
        restored = restarted.inspect(handle.task_id)
        assert restored.phase is not None
        assert restored.phase.kind == "repair-pipeline"
        assert restored.phase.version == 1
        assert restored.phase.phase == "verify"
        assert restored.phase.checkpoint["tests"] == ["pytest"]

        registry = TaskPhaseHandlerRegistry()

        async def handler(task, descriptor, state) -> str:
            return f"{task.task_id}:{descriptor.phase}:{state.status.value}"

        registry.register("repair-pipeline", 1, "verify", handler)
        assert registry.resolve_for(
            restarted.task(handle.task_id), restored) is handler

        with pytest.raises(ValueError, match="kind/version"):
            restarted.record_task_phase(
                handle.task_id,
                TaskPhaseDescriptor(
                    kind="repair-pipeline",
                    version=2,
                    phase="verify",
                ),
            )

    asyncio.run(scenario())


def test_lossy_progress_coalesces_and_flushes_before_critical_event() -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(
            progress_delay_seconds=60,
            progress_batch_size=8,
        )
        handle = runtime.submit(_task("progress-task"), ImmediateExecutor())
        await handle.wait()
        before = runtime.inspect(handle.task_id).sequence

        assert runtime.record_progress(
            handle.task_id,
            {"message": "compiling"},
            key="build-status",
        ) == 0
        assert runtime.record_progress(
            handle.task_id,
            {"message": "tests running"},
            key="build-status",
        ) == 0
        assert len(runtime.progress_coalescer.pending(handle.task_id)) == 1
        assert not [
            event for event in runtime.read_events(handle.task_id)
            if event.get("event_type") == "task_progress"
        ]

        runtime.record_event(
            handle.task_id,
            {"status": "finalizing"},
            event_type="task_finalizing",
        )
        progress = [
            event for event in runtime.read_events(handle.task_id)
            if event.get("event_type") == "task_progress"
        ]
        assert len(progress) == 1
        assert progress[0]["payload"]["message"] == "tests running"
        assert progress[0]["payload"]["progress_coalesced"] is True
        assert runtime.inspect(handle.task_id).sequence == before + 1

        with pytest.raises(ValueError, match="不是允许延迟"):
            runtime.record_progress(
                handle.task_id,
                {"status": "completed"},
                event_type="task_state_transition",
            )

    asyncio.run(scenario())


def test_query_engine_persists_only_coalesced_tool_progress(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=[
                Message.assistant(tool_calls=[
                    ToolCall(
                        "write-1",
                        "write_file",
                        {"path": "progress.txt", "content": "ok"},
                    ),
                ]),
                "done",
            ]),
            registry=ToolRegistry([WriteFileTool()]),
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        runtime = LocalTaskRuntime(progress_delay_seconds=60)
        facade = AgentRuntime(loop, task_runtime=runtime)
        query = facade.start_query(
            "write with progress",
            task_id="progress-query-task",
        )
        assert await query.wait() == "done"
        progress = [
            event for event in runtime.read_events(query.task_id)
            if event.get("event_type") == "ToolProgress"
        ]
        assert 1 <= len(progress) <= 3
        assert all(
            event["payload"]["progress_coalesced"] is True
            for event in progress
        )
        assert not any(
            event.get("event_type") in {
                "LLMStreamDelta", "LLMThinkingDelta", "ToolOutputDelta",
            }
            for event in runtime.read_events(query.task_id)
        )

    asyncio.run(scenario())
