"""Semantic trace projections: sub-agent events and trace diff analysis."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from difflib import SequenceMatcher
from typing import Any

from ..contracts.agent_semantics import (
    AgentSemanticKind,
    AgentSemanticRole,
    AgentSemanticSpan,
    AgentSemanticStatus,
    AgentSemanticTrace,
    TraceDiffComparability,
    TraceDiffDivergence,
    TraceDiffPair,
    TraceDiffReport,
    TraceDiffStage,
)
from .health_stats import _business_stage
from .models import EventEnvelope, stable_hash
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


__all__ = ["build_trace_diff_report", "consume_subagent_event"]

def build_trace_diff_report(
    success_trace: AgentSemanticTrace,
    failed_trace: AgentSemanticTrace,
    *,
    success_events: Iterable[EventEnvelope] = (),
    failed_events: Iterable[EventEnvelope] = (),
    success_manifest: Mapping[str, object] | None = None,
    failed_manifest: Mapping[str, object] | None = None,
    success_business_status: str = "",
    failed_business_status: str = "",
) -> TraceDiffReport:
    """Compare success/failed semantic traces and locate the divergence point.

    Read-only analysis only: never re-executes models, tools or side effects.
    Structural divergence is the first aligned stage difference; causal
    divergence is back-propagated from the failed trace's first failure span.
    """
    s_events = tuple(sorted(success_events, key=lambda item: item.sequence))
    f_events = tuple(sorted(failed_events, key=lambda item: item.sequence))
    s_stages = _diff_stages(success_trace, s_events)
    f_stages = _diff_stages(failed_trace, f_events)
    comparability = _diff_comparability(
        success_trace, failed_trace, s_events, f_events,
        success_manifest, failed_manifest,
        success_business_status, failed_business_status,
    )
    alignments = _align_stages(s_stages, f_stages)
    propagation, failure_id = _failure_propagation(failed_trace, f_events)
    divergence = _pick_divergence(alignments, propagation, failure_id, comparability)
    shared_prefix: list[TraceDiffPair] = []
    for pair in alignments:
        if pair.relation != "match":
            break
        shared_prefix.append(pair)
    return TraceDiffReport(
        success_run_id=_trace_run_id(success_trace, s_events, success_manifest),
        failed_run_id=_trace_run_id(failed_trace, f_events, failed_manifest),
        success_trace_id=success_trace.trace_id,
        failed_trace_id=failed_trace.trace_id,
        comparability=comparability,
        alignments=tuple(alignments),
        shared_prefix=tuple(shared_prefix),
        divergence=divergence,
        failure_propagation=propagation,
        only_in_success=tuple(
            item for item in alignments if item.relation == "only_success"),
        only_in_failed=tuple(
            item for item in alignments if item.relation == "only_failed"),
        changed=tuple(
            item for item in alignments if item.relation == "changed"),
        metadata={
            "read_only_projection": True,
            "source": "agent_semantic_trace",
            "success_stage_count": len(s_stages),
            "failed_stage_count": len(f_stages),
            "alignment_count": len(alignments),
            "equivalence_claimed": False,
        },
    )
def _diff_stages(
    trace: AgentSemanticTrace,
    events: Sequence[EventEnvelope],
) -> tuple[TraceDiffStage, ...]:
    stage_map = _diff_stage_map(trace, events)
    return tuple(
        stage_map[span.span_id] for span in sorted(
            trace.spans, key=lambda item: (item.started_at, item.span_id))
        if span.role is AgentSemanticRole.OPERATION and span.span_id in stage_map
    )
def _diff_stage_map(
    trace: AgentSemanticTrace,
    events: Sequence[EventEnvelope],
) -> dict[str, TraceDiffStage]:
    events_by_id = {event.event_id: event for event in events if event.event_id}
    stage_names = {
        event.event_id: name for event in events
        if (name := str(
            event.payload.get("business_stage")
            or event.payload.get("stage_name") or "").strip())
    }
    by_id = {span.span_id: span for span in trace.spans}
    output: dict[str, TraceDiffStage] = {}
    for span in trace.spans:
        business = _business_stage(span, stage_names)
        attrs = dict(business.attributes)
        if span.subtype:
            attrs["subtype"] = span.subtype
        if AgentSemanticKind(span.kind) is AgentSemanticKind.TOOL:
            for event_id in span.source_event_ids:
                event = events_by_id.get(event_id)
                if event is None or event.name != "tool_call_started":
                    continue
                tool_call = event.payload.get("tool_call")
                arguments = (
                    tool_call.get("arguments")
                    if isinstance(tool_call, Mapping) else None)
                if isinstance(arguments, Mapping):
                    attrs["arguments_digest"] = stable_hash(dict(arguments))
                break
        turn_id = _span_turn_id(span, by_id)
        if turn_id:
            attrs["turn_id"] = turn_id
        output[span.span_id] = TraceDiffStage(
            stage_id=span.span_id, span_id=span.span_id,
            name=business.name, kind=business.kind, role=business.role,
            subtype=business.subtype, status=business.status,
            started_at=span.started_at, ended_at=span.ended_at,
            input_summary=span.input_summary,
            output_summary=span.output_summary, error=span.error,
            source_event_ids=span.source_event_ids, attributes=attrs,
        )
    return output
def _span_turn_id(
    span: AgentSemanticSpan,
    by_id: Mapping[str, AgentSemanticSpan],
) -> str:
    current: AgentSemanticSpan | None = span
    seen: set[str] = set()
    while current is not None and current.span_id not in seen:
        seen.add(current.span_id)
        if AgentSemanticKind(current.kind) is AgentSemanticKind.ENTRY:
            return str(current.attributes.get("turn_id") or "")
        current = by_id.get(current.parent_span_id)
    return ""
def _stage_key(stage: TraceDiffStage) -> str:
    kind = stage.kind
    if kind == AgentSemanticKind.TOOL.value:
        tool = str(
            stage.attributes.get("tool_name")
            or stage.name.removeprefix("工具调用 · ") or "tool").strip()
        return f"TOOL:{tool}"
    if kind == AgentSemanticKind.LLM.value:
        return "LLM"
    if kind in {
        AgentSemanticKind.GUARDRAIL.value,
        AgentSemanticKind.HITL.value,
        AgentSemanticKind.MEMORY.value,
    }:
        return f"{kind}:{stage.subtype or kind.lower()}"
    return kind
def _changed_reasons(
    success: TraceDiffStage,
    failed: TraceDiffStage,
) -> tuple[str, ...]:
    reasons: list[str] = []
    for label, left, right in (
        ("kind", success.kind, failed.kind),
        ("subtype", success.subtype, failed.subtype),
        ("status", success.status, failed.status),
        ("error", success.error, failed.error),
    ):
        if left != right:
            reasons.append(f"{label}: {left or '-'} != {right or '-'}")
    for key in ("tool_name", "model", "provider", "arguments_digest", "decision"):
        left = str(success.attributes.get(key) or "")
        right = str(failed.attributes.get(key) or "")
        if left != right:
            reasons.append(f"{key}: {left or '-'} != {right or '-'}")
    return tuple(reasons)
def _pair(
    index: int,
    relation: str,
    success: TraceDiffStage | None,
    failed: TraceDiffStage | None,
    divergence_type: str = "",
    reasons: Sequence[str] = (),
) -> TraceDiffPair:
    return TraceDiffPair(
        index=index, relation=relation, success=success, failed=failed,
        divergence_type=divergence_type, reasons=tuple(reasons),
    )

def _align_stages(
    success_stages: Sequence[TraceDiffStage],
    failed_stages: Sequence[TraceDiffStage],
) -> list[TraceDiffPair]:
    pairs: list[TraceDiffPair] = []
    index = 0
    matcher = SequenceMatcher(
        a=[_stage_key(item) for item in success_stages],
        b=[_stage_key(item) for item in failed_stages],
        autojunk=False,
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        left_chunk = list(success_stages[i1:i2])
        right_chunk = list(failed_stages[j1:j2])
        if tag == "equal":
            for left, right in zip(left_chunk, right_chunk):
                reasons = _changed_reasons(left, right)
                pairs.append(_pair(
                    index, "changed" if reasons else "match", left, right,
                    _divergence_type(left, right) if reasons else "", reasons))
                index += 1
            continue
        if tag == "delete":
            for left in left_chunk:
                pairs.append(_pair(
                    index, "only_success", left, None,
                    _kind_type(left), (f"only in success: {left.name}",)))
                index += 1
            continue
        if tag == "insert":
            for right in right_chunk:
                pairs.append(_pair(
                    index, "only_failed", None, right,
                    _kind_type(right), (f"only in failed: {right.name}",)))
                index += 1
            continue
        for slot in range(max(len(left_chunk), len(right_chunk))):
            left_item = left_chunk[slot] if slot < len(left_chunk) else None
            right_item = right_chunk[slot] if slot < len(right_chunk) else None
            if left_item is not None and right_item is not None:
                reasons = _changed_reasons(left_item, right_item) or (
                    "aligned stage differs",)
                pairs.append(_pair(
                    index, "changed", left_item, right_item,
                    _divergence_type(left_item, right_item), reasons))
            elif left_item is not None:
                pairs.append(_pair(
                    index, "only_success", left_item, None,
                    _kind_type(left_item),
                    (f"only in success: {left_item.name}",)))
            elif right_item is not None:
                pairs.append(_pair(
                    index, "only_failed", None, right_item,
                    _kind_type(right_item),
                    (f"only in failed: {right_item.name}",)))
            index += 1
    return pairs

def _kind_type(stage: TraceDiffStage) -> str:
    return {
        AgentSemanticKind.TOOL.value: "tool_selection",
        AgentSemanticKind.LLM.value: "model_call",
        AgentSemanticKind.GUARDRAIL.value: "guardrail_decision",
        AgentSemanticKind.HITL.value: "approval",
        AgentSemanticKind.RETRIEVAL.value: "retrieval",
        AgentSemanticKind.MEMORY.value: "memory",
        AgentSemanticKind.COMPACTION.value: "compaction",
        AgentSemanticKind.INTERRUPT.value: "interrupt",
    }.get(stage.kind, "stage_diff")

def _divergence_type(
    success: TraceDiffStage,
    failed: TraceDiffStage,
) -> str:
    if success.kind != failed.kind:
        return (
            "tool_selection"
            if AgentSemanticKind.TOOL.value in {success.kind, failed.kind}
            else "stage_diff")
    if failed.kind == AgentSemanticKind.TOOL.value:
        if success.attributes.get("tool_name") != failed.attributes.get("tool_name"):
            return "tool_selection"
        if success.attributes.get("arguments_digest") != failed.attributes.get("arguments_digest"):
            return "tool_arguments"
        if success.status != failed.status or success.error != failed.error:
            return "tool_failure"
        return "tool_call"
    if failed.kind == AgentSemanticKind.LLM.value:
        if (success.attributes.get("model"), success.attributes.get("provider")) != (
            failed.attributes.get("model"), failed.attributes.get("provider")
        ):
            return "model_route"
        if success.status != failed.status or success.error != failed.error:
            return "model_outcome"
        return "model_call"
    return _kind_type(failed)

def _trace_run_id(
    trace: AgentSemanticTrace,
    events: Sequence[EventEnvelope],
    manifest: Mapping[str, object] | None,
) -> str:
    if manifest is not None and str(manifest.get("run_id") or "").strip():
        return str(manifest.get("run_id")).strip()
    return next((item.run_id for item in events if item.run_id), "") or trace.trace_id

def _trace_runtime_status(
    trace: AgentSemanticTrace,
    events: Sequence[EventEnvelope],
) -> str:
    entries = [
        span for span in trace.spans
        if AgentSemanticKind(span.kind) is AgentSemanticKind.ENTRY
    ]
    if entries:
        latest = max(entries, key=lambda item: (item.started_at, item.span_id))
        value = AgentSemanticStatus(latest.status).value
        return "running" if value == "unknown" else value
    return {
        "run_finished": "succeeded",
        "run_failed": "failed",
        "run_cancelled": "cancelled",
    }.get(events[-1].name if events else "", "unknown")

def _workflow_identity(
    trace: AgentSemanticTrace,
    events: Sequence[EventEnvelope],
) -> tuple[str, str]:
    for span in trace.spans:
        if AgentSemanticKind(span.kind) is AgentSemanticKind.WORKFLOW:
            attrs = span.attributes
            return (
                str(attrs.get("id") or attrs.get("workflow_id") or "").strip(),
                str(attrs.get("task_type") or "").strip(),
            )
    for event in events:
        if event.name != "run_started":
            continue
        workflow = event.payload.get("workflow")
        if isinstance(workflow, Mapping):
            return (
                str(workflow.get("id") or workflow.get("workflow_id") or "").strip(),
                str(workflow.get("task_type") or "").strip(),
            )
    return "", ""

def _input_fingerprint(events: Sequence[EventEnvelope]) -> str:
    for event in events:
        if event.name != "run_started":
            continue
        raw = str(event.payload.get("input") or "").strip()
        if not raw:
            application = event.payload.get("application")
            if isinstance(application, Mapping):
                raw = str(application.get("goal") or "").strip()
        return stable_hash(raw) if raw else ""
    return ""

def _manifest_text(
    manifest: Mapping[str, object] | None,
    key: str,
) -> str:
    return str((manifest or {}).get(key) or "").strip()

def _manifest_differences(
    success: Mapping[str, object] | None,
    failed: Mapping[str, object] | None,
) -> list[str]:
    if success is None or failed is None:
        return []
    return [
        f"{key}: {success.get(key) or '-'} != {failed.get(key) or '-'}"
        for key in (
            "provider", "model", "run_mode", "permission_mode",
            "config_hash", "tool_catalog_hash",
        )
        if success.get(key) != failed.get(key)
    ]

def _diff_comparability(
    success_trace: AgentSemanticTrace,
    failed_trace: AgentSemanticTrace,
    success_events: Sequence[EventEnvelope],
    failed_events: Sequence[EventEnvelope],
    success_manifest: Mapping[str, object] | None,
    failed_manifest: Mapping[str, object] | None,
    success_business_status: str,
    failed_business_status: str,
) -> TraceDiffComparability:
    s_session = _manifest_text(
        success_manifest, "session_id") or success_trace.session_id or next(
        (item.session_id for item in success_events if item.session_id), "")
    f_session = _manifest_text(
        failed_manifest, "session_id") or failed_trace.session_id or next(
        (item.session_id for item in failed_events if item.session_id), "")
    s_wf, s_type = _workflow_identity(success_trace, success_events)
    f_wf, f_type = _workflow_identity(failed_trace, failed_events)
    s_fp, f_fp = (
        _input_fingerprint(success_events), _input_fingerprint(failed_events))
    config_diff = _manifest_differences(success_manifest, failed_manifest)
    warnings: list[str] = []
    if s_fp and f_fp and s_fp != f_fp:
        warnings.append("input_mismatch")
    elif not s_fp or not f_fp:
        warnings.append("input_fingerprint_missing")
    if s_wf and f_wf and s_wf != f_wf:
        warnings.append(f"workflow_mismatch: {s_wf} != {f_wf}")
    if s_type and f_type and s_type != f_type:
        warnings.append(f"task_type_mismatch: {s_type} != {f_type}")
    if s_session and f_session and s_session != f_session:
        warnings.append("session_mismatch")
    if config_diff:
        warnings.append("config_differences")
    hard = any(item.startswith((
        "input_mismatch", "workflow_mismatch", "task_type_mismatch"))
        for item in warnings)
    return TraceDiffComparability(
        success_run_id=_trace_run_id(
            success_trace, success_events, success_manifest),
        failed_run_id=_trace_run_id(
            failed_trace, failed_events, failed_manifest),
        success_trace_id=success_trace.trace_id,
        failed_trace_id=failed_trace.trace_id,
        same_session=bool(s_session and f_session and s_session == f_session),
        same_workflow=bool(s_wf and f_wf and s_wf == f_wf),
        same_input=bool(s_fp and f_fp and s_fp == f_fp),
        same_task_type=bool(s_type and f_type and s_type == f_type),
        success_status=_trace_runtime_status(success_trace, success_events),
        failed_status=_trace_runtime_status(failed_trace, failed_events),
        success_business_status=success_business_status,
        failed_business_status=failed_business_status,
        success_input_fingerprint=s_fp,
        failed_input_fingerprint=f_fp,
        config_differences=tuple(config_diff),
        warnings=tuple(warnings),
        comparable=not hard,
    )

def _failure_propagation(
    trace: AgentSemanticTrace,
    events: Sequence[EventEnvelope],
) -> tuple[tuple[TraceDiffStage, ...], str]:
    failed = {
        AgentSemanticStatus.FAILED, AgentSemanticStatus.DENIED}
    failure = next((
        span for span in sorted(
            trace.spans, key=lambda item: (item.started_at, item.span_id))
        if span.role is AgentSemanticRole.OPERATION
        and AgentSemanticStatus(span.status) in failed
    ), None)
    if failure is None:
        failure = next((
            span for span in sorted(
                trace.spans, key=lambda item: (item.started_at, item.span_id))
            if AgentSemanticStatus(span.status) in failed
        ), None)
    if failure is None:
        return (), ""
    stage_map = _diff_stage_map(trace, events)
    by_id = {span.span_id: span for span in trace.spans}
    chain: list[TraceDiffStage] = []
    current: AgentSemanticSpan | None = failure
    seen: set[str] = set()
    while current is not None and current.span_id not in seen:
        seen.add(current.span_id)
        stage = stage_map.get(current.span_id)
        if stage is not None:
            chain.append(stage)
        current = by_id.get(current.parent_span_id)
    return tuple(chain), failure.span_id

def _pick_divergence(
    alignments: Sequence[TraceDiffPair],
    failure_propagation: Sequence[TraceDiffStage],
    failure_span_id: str,
    comparability: TraceDiffComparability,
) -> TraceDiffDivergence | None:
    candidates = [
        (index, pair) for index, pair in enumerate(alignments)
        if pair.relation != "match"
    ]
    if candidates:
        failure_ids = {item.span_id for item in failure_propagation}
        failure_index = next((
            index for index, pair in enumerate(alignments)
            if pair.failed is not None
            and pair.failed.span_id == failure_span_id
        ), len(alignments))
        causal = next((
            item for item in candidates
            if failure_span_id and (
                (item[1].failed is not None
                 and item[1].failed.span_id in failure_ids)
                or item[0] <= failure_index)
        ), None)
        index, pair = causal if causal is not None else candidates[0]
        is_causal = causal is not None and bool(failure_propagation)
        confidence = 0.85 if is_causal else 0.6
        if not comparability.comparable:
            confidence = min(confidence, 0.5)
        return TraceDiffDivergence(
            index=index,
            type=pair.divergence_type or "stage_diff",
            reason="; ".join(pair.reasons) or pair.relation,
            causal=is_causal,
            confidence=confidence,
            success=pair.success,
            failed=pair.failed,
            evidence={
                "success_span_id": (
                    pair.success.span_id if pair.success else ""),
                "failed_span_id": (
                    pair.failed.span_id if pair.failed else ""),
                "success_event_ids": (
                    list(pair.success.source_event_ids)
                    if pair.success else []),
                "failed_event_ids": (
                    list(pair.failed.source_event_ids)
                    if pair.failed else []),
                "reasons": list(pair.reasons),
            },
        )
    if (
        comparability.success_status != comparability.failed_status
        or comparability.success_business_status
        != comparability.failed_business_status
    ):
        kind = (
            "acceptance_outcome"
            if comparability.success_business_status
            != comparability.failed_business_status else "runtime_outcome")
        return TraceDiffDivergence(
            index=len(alignments),
            type=kind,
            reason=(
                f"runtime: {comparability.success_status} -> "
                f"{comparability.failed_status}; business: "
                f"{comparability.success_business_status or '-'} -> "
                f"{comparability.failed_business_status or '-'}"),
            causal=False,
            confidence=0.6 if comparability.comparable else 0.4,
            evidence={
                "success_status": comparability.success_status,
                "failed_status": comparability.failed_status,
                "success_business_status": comparability.success_business_status,
                "failed_business_status": comparability.failed_business_status,
            },
        )
    return None
