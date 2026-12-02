"""Sub-Agent semantic trace projection."""

from __future__ import annotations

from typing import Any, Mapping

from ..contracts.agent_semantics import AgentSemanticKind, AgentSemanticStatus
from .models import EventEnvelope
from .semantic_state import semantic_status, semantic_tool_status
from .tool_diagnostics import infrastructure_boundary


def consume_subagent_event(
    builder: Any,
    event: EventEnvelope,
    at: float,
) -> bool:
    name = event.name
    if name == "subagent_spawned":
        _started(builder, event, at)
        return True
    if name == "subagent_feed_updated":
        _feed(builder, event, at)
        return True
    if name == "subagent_state_changed":
        _state(builder, event)
        return True
    if name == "subagent_finished":
        _finished(builder, event, at)
        return True
    return False


def _started(builder: Any, event: EventEnvelope, at: float) -> None:
    agent_id = str(event.payload.get("agent_id") or event.event_id)
    parent_tool_id = str(event.payload.get("parent_tool_call_id") or "")
    parent_tool = builder.tools.get(parent_tool_id)
    parent = (
        parent_tool.span_id if parent_tool is not None
        else builder.current_tool.span_id if builder.current_tool
        else builder._agent_parent()
    )
    span = builder._add(
        builder._span_id("agent", f"sub:{agent_id}"),
        parent,
        AgentSemanticKind.AGENT,
        f"invoke_agent {event.payload.get('definition') or agent_id}",
        at,
        event,
        {
            "agent_id": agent_id,
            "agent_role": "subagent",
            "definition": event.payload.get("definition", ""),
            "delegation_id": event.payload.get("delegation_id", ""),
            "parent_task_id": event.payload.get("parent_task_id", ""),
            "relation_kind": event.payload.get("relation_kind", ""),
        },
        input_summary=(
            f"{len(str(event.payload.get('task') or ''))} task chars"),
    )
    builder.subagents[agent_id] = span


def _feed(builder: Any, event: EventEnvelope, at: float) -> None:
    payload = event.payload
    agent_id = str(payload.get("agent_id") or "")
    parent = builder.subagents.get(agent_id)
    if parent is None:
        return
    kind = str(payload.get("kind") or "")
    data = payload.get("data")
    data = dict(data) if isinstance(data, Mapping) else {}
    if kind == "step_started":
        previous = builder.sub_steps.get(agent_id)
        if previous is not None and not previous.ended_at:
            previous.close(
                at,
                AgentSemanticStatus.SUCCEEDED,
                source_event_id=event.event_id,
            )
        step = builder._add(
            builder._span_id(
                "step", f"{agent_id}:{data.get('step', 0)}"),
            parent.span_id,
            AgentSemanticKind.STEP,
            f"step {data.get('step', 0)}",
            at,
            event,
            data,
            input_summary=f"step {data.get('step', 0)}",
        )
        builder.sub_steps[agent_id] = step
    elif kind == "llm_completed":
        step_parent = builder.sub_steps.get(agent_id, parent)
        started = float(data.get("started_at") or at)
        ended = float(data.get("finished_at") or at)
        llm = builder._add(
            builder._span_id(
                "llm", str(data.get("attempt_id") or event.event_id)),
            step_parent.span_id,
            AgentSemanticKind.LLM,
            f"chat {data.get('model') or 'model'}",
            started,
            event,
            data,
            input_summary=(
                f"{data.get('provider') or 'provider'}/"
                f"{data.get('requested_model') or data.get('model') or 'model'}"),
            output_summary=(
                f"{data.get('output_tokens', 0)} output tokens"),
            error=str(data.get("error_kind") or ""),
        )
        llm.close(
            ended,
            semantic_status(str(data.get("outcome") or "")),
            source_event_id=event.event_id,
        )
    elif kind == "tool_started":
        step_parent = builder.sub_steps.get(agent_id, parent)
        call_id = str(data.get("tool_call_id") or event.event_id)
        tool = builder._add(
            builder._span_id("tool", f"{agent_id}:{call_id}"),
            step_parent.span_id,
            AgentSemanticKind.TOOL,
            f"execute_tool {data.get('tool_name') or 'tool'}",
            at,
            event,
            data,
            input_summary=str(data.get("tool_name") or "tool"),
        )
        builder.sub_tools[f"{agent_id}:{call_id}"] = tool
    elif kind == "tool_completed":
        call_id = str(data.get("tool_call_id") or "")
        completed_tool = builder.sub_tools.get(f"{agent_id}:{call_id}")
        if completed_tool is None:
            return
        execution = data.get("execution")
        execution = execution if isinstance(execution, Mapping) else {}
        diagnostics = data.get("diagnostics")
        diagnostics = (
            diagnostics if isinstance(diagnostics, Mapping) else {})
        started = float(execution.get("started_at") or completed_tool.started_at)
        ended = float(execution.get("ended_at") or at)
        completed_tool.started_at = started
        completed_tool.close(
            ended,
            semantic_tool_status(execution, data),
            source_event_id=event.event_id,
            output_summary="tool completed",
            error=(
                str(execution.get("error_category") or "")
                if bool(data.get("is_error")) else ""
            ),
            attributes={"execution": dict(execution)},
        )
        environment = execution.get("environment")
        environment = (
            environment if isinstance(environment, Mapping) else {})
        boundary = infrastructure_boundary(
            execution, diagnostics, environment)
        if boundary is not None:
            infrastructure = builder._add(
                builder._span_id(
                    "infrastructure",
                    f"{agent_id}:{call_id}:{boundary.kind}",
                ),
                completed_tool.span_id,
                AgentSemanticKind.INFRASTRUCTURE,
                f"{boundary.kind}.call",
                started,
                event,
                {
                    "agent_id": agent_id,
                    "tool_call_id": call_id,
                    "tool_name": data.get("tool_name", ""),
                    "runtime": boundary.runtime,
                    "boundary_kind": boundary.kind,
                    "mcp_server": boundary.mcp_server,
                    "sandbox_backend": boundary.sandbox_backend,
                    "environment_id": boundary.environment_id,
                },
            )
            infrastructure.close(
                ended,
                semantic_tool_status(execution, data),
                source_event_id=event.event_id,
            )
    elif kind == "context_compressed":
        step_parent = builder.sub_steps.get(agent_id, parent)
        attempt = data.get("summary_attempt")
        attempt = attempt if isinstance(attempt, Mapping) else {}
        compaction = builder._add(
            builder._span_id(
                "compaction", f"{agent_id}:{event.event_id}"),
            step_parent.span_id,
            AgentSemanticKind.COMPACTION,
            "context.compressed",
            float(attempt.get("started_at") or at),
            event,
            data,
            input_summary=f"{data.get('before_tokens', 0)} tokens",
            output_summary=f"{data.get('after_tokens', 0)} tokens",
        )
        if attempt:
            llm = builder._add(
                builder._span_id(
                    "llm",
                    f"{agent_id}:{attempt.get('attempt_id') or event.event_id}",
                ),
                compaction.span_id,
                AgentSemanticKind.LLM,
                f"chat {attempt.get('model') or 'summary model'}",
                float(attempt.get("started_at") or at),
                event,
                dict(attempt),
                input_summary="context summary prompt",
                output_summary="context summary",
                error=str(attempt.get("error_kind") or ""),
            )
            llm.close(
                float(attempt.get("finished_at") or at),
                semantic_status(str(attempt.get("outcome") or "")),
                source_event_id=event.event_id,
            )
        compaction.close(
            max(at, float(attempt.get("finished_at") or at)),
            AgentSemanticStatus.SUCCEEDED,
            source_event_id=event.event_id,
        )


def _state(builder: Any, event: EventEnvelope) -> None:
    agent_id = str(event.payload.get("agent_id") or "")
    span = builder.subagents.get(agent_id)
    if span is not None:
        span.attributes["state"] = event.payload.get("status", "")


def _finished(builder: Any, event: EventEnvelope, at: float) -> None:
    agent_id = str(event.payload.get("agent_id") or "")
    span = builder.subagents.get(agent_id)
    if span is None:
        return
    step = builder.sub_steps.get(agent_id)
    if step is not None and not step.ended_at:
        step.close(
            at,
            semantic_status(str(event.payload.get("status") or "")),
            source_event_id=event.event_id,
        )
    span.close(
        at,
        semantic_status(str(event.payload.get("status") or "")),
        source_event_id=event.event_id,
        output_summary=str(event.payload.get("status") or ""),
        error=(
            str(event.payload.get("status") or "")
            if semantic_status(str(event.payload.get("status") or ""))
            is AgentSemanticStatus.FAILED else ""
        ),
        attributes={
            "accepted": bool(event.payload.get("accepted")),
            "preview_chars": len(str(event.payload.get("preview") or "")),
        },
    )


__all__ = ["consume_subagent_event"]
