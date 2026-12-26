"""External semantic event categories, visibility and envelope stability."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.contracts.semantic_events import (
    EventVisibility,
    SemanticCategory,
)
from krelcode.core.events import ApprovalResolved, ArtifactLifecycleChanged, ErrorClassified, LLMThinkingDelta, MiddlewareEvaluated, ProgressUpdated, TaskStateChanged, UsageUpdated
from krelcode.core.context_events import ContextAssembled
from krelcode.core.context_usage import ContextUsageSnapshot
from krelcode.core.session_events import SessionEvent
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.semantic_protocol import classify_event, event_cursor
from krelcode.state.session.envelope import SessionEnvelope
from krelcode.state.session.stream_json import StreamJsonEncoder, StreamJsonMetadata
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def metadata(*, include_debug: bool = False) -> StreamJsonMetadata:
    return StreamJsonMetadata(
        session_id="session-1",
        cwd="/workspace",
        provider="mock",
        model="mock",
        include_debug=include_debug,
        include_semantic_envelope=True,
    )


def query_event(event, sequence: int = 0, task_id: str = "task-1") -> SessionEvent:
    return SessionEvent(
        turn_id="turn-1",
        sequence=sequence,
        event=event,
        session_id="session-1",
        task_id=task_id,
        call_id="call-1",
    )


def test_semantic_classification_covers_all_public_categories() -> None:
    cases = [
        (
            TaskStateChanged("task-1", "running"),
            SemanticCategory.STATE,
            EventVisibility.USER,
        ),
        (
            ProgressUpdated("model", milestone="started"),
            SemanticCategory.PROGRESS,
            EventVisibility.USER,
        ),
        (
            ApprovalResolved("request-1", "approved"),
            SemanticCategory.APPROVAL,
            EventVisibility.USER,
        ),
        (
            ArtifactLifecycleChanged("artifact-1", "ready"),
            SemanticCategory.ARTIFACT,
            EventVisibility.USER,
        ),
        (
            ErrorClassified("tool", "failed", "boom"),
            SemanticCategory.ERROR,
            EventVisibility.USER,
        ),
        (
            UsageUpdated({"tokens": 1}),
            SemanticCategory.USAGE,
            EventVisibility.OPERATOR,
        ),
        (
            LLMThinkingDelta("hidden"),
            SemanticCategory.INTERNAL,
            EventVisibility.DEBUG,
        ),
        (
            MiddlewareEvaluated("prepare", "continue"),
            SemanticCategory.INTERNAL,
            EventVisibility.DEBUG,
        ),
        (
            ContextAssembled(ContextUsageSnapshot(
                turn_id="turn-1",
                step=1,
                estimated_input_tokens=10,
            )),
            SemanticCategory.USAGE,
            EventVisibility.OPERATOR,
        ),
    ]

    for event, category, visibility in cases:
        result = classify_event(event)
        assert result.category is category
        assert result.visibility is visibility


def test_semantic_envelope_is_stable_and_debug_is_opt_in() -> None:
    encoder = StreamJsonEncoder(metadata())
    event = query_event(TaskStateChanged(
        task_id="task-1",
        state="waiting",
        wait_kind="approval",
        resume_token="resume-1",
    ))

    first = encoder.encode(event)
    second = encoder.encode(event)

    assert first["event_id"] == second["event_id"]
    assert first["cursor"] == event_cursor(
        task_id="task-1",
        turn_id="turn-1",
        sequence=0,
    )
    assert first["category"] == "state"
    assert first["visibility"] == "user"
    assert first["task_state"] == "waiting"
    routed = SessionEnvelope.from_session_event(event)
    assert routed.category is SemanticCategory.STATE
    assert routed.visibility is EventVisibility.USER
    assert routed.event_id == first["event_id"]
    assert not encoder.is_visible(query_event(LLMThinkingDelta("hidden")))
    assert not encoder.is_visible(query_event(
        MiddlewareEvaluated("prepare", "continue")))
    assert encoder.is_visible(query_event(
        ContextAssembled(ContextUsageSnapshot(
            turn_id="turn-1",
            step=1,
            estimated_input_tokens=10,
        ))))

    debug_encoder = StreamJsonEncoder(metadata(include_debug=True))
    assert debug_encoder.is_visible(query_event(
        LLMThinkingDelta("hidden")))


def test_stream_encodes_approval_artifact_error_usage_and_progress() -> None:
    encoder = StreamJsonEncoder(metadata())
    events = [
        ApprovalResolved(
            "approval-1",
            "approved",
            tool_call_id="call-2",
            tool_name="run_command",
            grant_id="grant-1",
            revalidation="passed",
        ),
        ArtifactLifecycleChanged(
            "artifact-1",
            "ready",
            digest="sha256:abc",
            task_id="task-1",
        ),
        ErrorClassified(
            "tool",
            "runtime_exception",
            "command failed",
            retryable=True,
            recovery_options=("retry",),
        ),
        UsageUpdated({"tokens": 20, "cost_usd": 0.01}),
        ProgressUpdated(
            "verify",
            milestone="tests",
            completed=2,
            total=3,
            percent=66.67,
        ),
    ]

    encoded = [
        encoder.encode(query_event(event, index))
        for index, event in enumerate(events)
    ]

    assert [item["category"] for item in encoded] == [
        "approval", "artifact", "error", "usage", "progress",
    ]
    assert encoded[1]["subtype"] == "changed"
    assert encoded[2]["error_message"] == "command failed"
    assert encoded[3]["usage"]["tokens"] == 20
    assert encoded[4]["percent"] == 66.67


def test_runtime_emits_task_state_progress_usage_and_terminal_state(
    tmp_path: Path,
) -> None:
    loop = AgentLoop(
        llm=MockProvider(scripted=["done"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    events = []
    loop.bus.subscribe(events.append)
    runtime = AgentRuntime(loop)

    assert asyncio.run(runtime.run_once("hello")) == "done"

    states = [
        event.state for event in events
        if isinstance(event, TaskStateChanged)
    ]
    assert states[:2] == ["running", "completed"]
    assert any(isinstance(event, ProgressUpdated) for event in events)
    assert any(isinstance(event, UsageUpdated) for event in events)
    assert events[-1].__class__.__name__ == "RunFinished"
