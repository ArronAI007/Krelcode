"""Coarse model request/response persistence."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.agent.loop import AgentLoop
from krelcode.agent.runtime import AgentRuntime
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.llm.providers.mock import MockProvider
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.safety.policy import AllowAllPolicy
from krelcode.tools.base import ToolContext
from krelcode.tools.registry import ToolRegistry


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
