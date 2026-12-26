"""Unified Harness Action lifecycle, result evidence and state patches."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.query import QueryEvent
from krelcode.contracts.tool import ToolExecutionRuntime, ToolResult
from krelcode.contracts.tool_execution import (
    ActionPatchOperation,
    ActionStatePatch,
    ActionResultStatus,
    ToolExecutionResult,
    ToolIntent,
)
from krelcode.core.events import ActionStateChanged, AgentEvent, EventBus
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.stream_json import StreamJsonEncoder, StreamJsonMetadata
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


class EchoTool:
    name = "echo"
    description = "echo a message"
    parameters = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
    }

    async def execute(self, args, ctx):
        return ToolResult(content=f"echo: {args['message']}")


class PatchRuntime:
    def __init__(self) -> None:
        self.intent: ToolIntent | None = None

    def supports(self, intent: ToolIntent) -> bool:
        return True

    async def execute(self, intent: ToolIntent) -> ToolExecutionResult:
        self.intent = intent
        patch = ActionStatePatch(
            patch_id="patch-1",
            action_id=intent.action.action_id if intent.action else "",
            operations=(ActionPatchOperation(
                "upsert",
                {
                    "kind": "decision",
                    "content": "action patch committed by harness",
                    "id": "decision:action-patch",
                },
            ),),
        )
        return ToolExecutionResult(
            content="patched",
            runtime=ToolExecutionRuntime.LOCAL,
            state_patch=patch,
            evidence={"environment": "test"},
        )


def _loop(
    tmp_path: Path,
    *,
    scripted,
    runtime=None,
) -> tuple[AgentLoop, list[AgentEvent]]:
    bus = EventBus()
    events: list[AgentEvent] = []
    bus.subscribe(events.append)
    loop = AgentLoop(
        llm=MockProvider(scripted=scripted),
        registry=ToolRegistry([EchoTool()]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        bus=bus,
        system_prompt="SYS",
        execution_runtime=runtime,
    )
    return loop, events


def test_harness_commits_action_state_patch_centrally(tmp_path: Path) -> None:
    runtime = PatchRuntime()
    loop, events = _loop(
        tmp_path,
        scripted=[
            Message.assistant(tool_calls=[
                ToolCall("call-1", "echo", {"message": "hi"})]),
            "done",
        ],
        runtime=runtime,
    )

    assert asyncio.run(loop.run("run action")) == "done"

    assert runtime.intent is not None
    assert runtime.intent.action is not None
    assert runtime.intent.action.capability_id == "echo"
    assert runtime.intent.action.idempotency_key.startswith("action-")
    statuses = [
        event.status for event in events
        if isinstance(event, ActionStateChanged)
    ]
    assert statuses == [
        "requested",
        "validated",
        "authorized",
        "running",
        "succeeded",
    ]
    decisions = [
        entry for entry in loop.working_context_store.snapshot().entries
        if entry.id == "decision:action-patch"
    ]
    assert len(decisions) == 1
    assert "harness" in decisions[0].content


def test_unknown_tool_still_has_action_failure_lifecycle(tmp_path: Path) -> None:
    loop, events = _loop(
        tmp_path,
        scripted=[
            Message.assistant(tool_calls=[
                ToolCall("missing-1", "missing", {})]),
            "recovered",
        ],
    )

    assert asyncio.run(loop.run("unknown")) == "recovered"
    statuses = [
        event.status for event in events
        if isinstance(event, ActionStateChanged)
    ]
    assert statuses[0] == "requested"
    assert statuses[-1] == "failed"
    assert "未知工具" in loop.history[3].content


def test_action_state_is_supported_by_stream_json(tmp_path: Path) -> None:
    event = ActionStateChanged(
        action_id="action-1",
        status="waiting_result",
        capability_id="run_command",
        detail={"risk": "high", "retryable": True},
    )
    payload = StreamJsonEncoder(StreamJsonMetadata(
        session_id="session-1",
        cwd=str(tmp_path),
        provider="mock",
        model="mock-model",
    )).encode(QueryEvent("turn-1", 1, event))

    assert payload["type"] == "action"
    assert payload["subtype"] == "state"
    assert payload["action_id"] == "action-1"
    assert payload["status"] == "waiting_result"
    assert payload["state"]["retryable"] is True
