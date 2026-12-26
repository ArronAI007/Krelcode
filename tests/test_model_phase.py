"""Coarse model request/response persistence."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.model_phase import (
    ModelAttemptLimitExceeded,
    ModelPhaseRecord,
    ModelPhaseStatus,
)
from krelcode.contracts.tool_invocation import (
    ModelToolDispatch,
    ToolInvocationRecord,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool


class FailingProvider:
    name = "failing"
    model = "broken-model"

    async def stream(self, messages, tools=None):
        del messages, tools
        raise RuntimeError("provider unavailable")
        yield


def _loop(tmp_path: Path, llm: object) -> AgentLoop:
    return AgentLoop(
        llm=llm,  # type: ignore[arg-type]
        registry=ToolRegistry([]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )


def test_model_request_and_response_phases_are_durable(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = AgentRuntime(
            _loop(tmp_path, MockProvider(scripted=["answer"])),
            task_runtime=LocalTaskRuntime(
                state_path=tmp_path / "runtime" / "tasks.json",
            ),
        )
        request = ApplicationRequestFactory.from_input_source(
            "headless",
            goal="persist model phases",
        )
        result = await runtime.run_once(
            "persist model phases",
            application_request=request,
            task_id="model-phase-task",
        )
        assert result == "answer"
        phases = [
            event["payload"]
            for event in runtime.task_events("model-phase-task")
            if event.get("event_type") == "model_phase"
        ]
        assert [item["phase"] for item in phases] == [
            "request_prepared",
            "response_committed",
        ]
        assert phases[0]["request_digest"]
        assert phases[1]["response"]["content"] == "answer"
        assert phases[1]["response_digest"]
        assert not any(
            key in phases[0] for key in ("stream_delta", "thinking_delta"))

    asyncio.run(scenario())


def test_model_failure_phase_is_durable(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = AgentRuntime(
            _loop(tmp_path, FailingProvider()),
            task_runtime=LocalTaskRuntime(
                state_path=tmp_path / "runtime" / "tasks.json",
            ),
        )
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await runtime.run_once(
                "fail",
                application_request=ApplicationRequestFactory.from_input_source(
                    "headless",
                    goal="fail",
                ),
                task_id="model-failure-task",
            )
        phases = [
            event["payload"]
            for event in runtime.task_events("model-failure-task")
            if event.get("event_type") == "model_phase"
        ]
        assert [item["phase"] for item in phases] == [
            "request_prepared",
            "failed",
        ]
        assert "provider unavailable" in phases[-1]["error"]

    asyncio.run(scenario())


def test_model_response_and_tool_invocations_are_committed_together(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=[
                Message.assistant(tool_calls=[
                    ToolCall(
                        "write-1",
                        "write_file",
                        {"path": "durable.txt", "content": "ok"},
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
        task_runtime = LocalTaskRuntime()
        runtime = AgentRuntime(loop, task_runtime=task_runtime)
        request = ApplicationRequestFactory.from_input_source(
            "headless",
            goal="persist tool dispatch",
        )
        assert await runtime.run_once(
            "persist tool dispatch",
            application_request=request,
            task_id="model-tools-task",
        ) == "done"

        state = task_runtime.inspect("model-tools-task")
        assert state.phase is not None
        dispatch = state.phase.checkpoint["model_tool_dispatch"]
        invocation = dispatch["invocations"][0]
        assert invocation["tool_call_id"] == "write-1"
        assert invocation["status"] == "succeeded"
        assert state.phase.dependency_task_ids == ()

        events = task_runtime.read_events("model-tools-task")
        response = next(
            event for event in events
            if event.get("event_type") == "model_phase"
            and event.get("payload", {}).get("phase")
            == "response_committed"
            and event.get("payload", {}).get("tool_invocations")
        )
        assert response["payload"]["tool_invocations"][0][
            "status"] == "pending"
        assert response["payload"]["task_phase"][
            "dependency_task_ids"] == [
            response["payload"]["tool_invocations"][0]["invocation_id"]]
        result_event = next(
            event for event in events
            if event.get("event_type") == "tool_invocation_result"
        )
        commit = result_event["payload"]["_runtime_commit"]["state_patch"]
        assert commit["side_effects"][0]["status"] == "committed"

    asyncio.run(scenario())


def test_model_request_restart_budget_blocks_repeated_phase(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = AgentRuntime(
            _loop(tmp_path, MockProvider(scripted=["answer"])),
            task_runtime=LocalTaskRuntime(),
            max_model_phase_restarts=1,
        )
        await runtime.run_once(
            "budget",
            application_request=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="budget",
            ),
            task_id="model-budget-task",
        )
        phases = [
            event["payload"]
            for event in runtime.task_events("model-budget-task")
            if event.get("event_type") == "model_phase"
        ]
        request_id = str(phases[0]["request_id"])
        with pytest.raises(ModelAttemptLimitExceeded):
            await runtime._record_model_phase(ModelPhaseRecord(
                task_id="model-budget-task",
                turn_id=str(phases[0]["turn_id"]),
                phase=ModelPhaseStatus.REQUEST_PREPARED,
                step=0,
                request_id=request_id,
            ))

    asyncio.run(scenario())


def test_resume_does_not_replay_unconfirmed_side_effect_invocation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=["unused"]),
            registry=ToolRegistry([WriteFileTool()]),
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        invocation = ToolInvocationRecord(
            invocation_id="task-1:turn-1:0:tool:write-1",
            parent_task_id="task-1",
            turn_id="turn-1",
            step=0,
            tool_call_id="write-1",
            tool_name="write_file",
            arguments={"path": "unsafe.txt", "content": "must not write"},
            side_effect_kind="file_mutation",
            replay_safe=False,
        )
        dispatch = ModelToolDispatch(
            step=0,
            request_id="turn-1:model:0",
            response={
                "content": None,
                "tool_calls": [{
                    "id": "write-1",
                    "name": "write_file",
                    "arguments": {
                        "path": "unsafe.txt",
                        "content": "must not write",
                    },
                }],
            },
            finish_reason="tool_calls",
            invocations=(invocation,),
        )
        tool_pool = TurnToolPool(
            loop.registry,
            intent=loop._turn_intent,
            runtime=loop._turn_tool_context.runtime,
        )
        resumed = await loop.model_executor._resume_tool_dispatch(
            dispatch,
            tool_pool=tool_pool,
        )

        assert not (tmp_path / "unsafe.txt").exists()
        assert resumed.tool_results[0].status.value == "unknown"
        assert resumed.tool_results[0].is_error is True

    asyncio.run(scenario())
