"""Small statistics and business-flow projection helpers."""


import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from ..contracts.agent_semantics import (
    AgentSemanticKind,
    AgentSemanticRole,
    AgentSemanticSpan,
    AgentSemanticStatus,
    AgentSemanticTrace,
    BusinessFlow,
    BusinessFlowReport,
    BusinessFlowStage,
)
from ..contracts.execution_health import ExecutionSpanRef
from .models import EventEnvelope


def _percentile(
    values: Sequence[float],
    fraction: float,
) -> float | None:
    if not values:
        return None
    ordered = sorted(float(item) for item in values if math.isfinite(item))
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def sequence_gaps(events: Sequence[EventEnvelope]) -> int:
    if not events:
        return 0
    expected = events[0].sequence
    gaps = 0
    for event in events:
        if event.sequence != expected:
            gaps += 1
        expected = event.sequence + 1
    return gaps


def _distinct(values: Iterable[object]) -> list[str]:
    return sorted({
        text for value in values
        if (text := str(value or "").strip())
    })


def _canonical(value: object) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return str(value)


def _int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


def _float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _ref(span: AgentSemanticSpan) -> ExecutionSpanRef:
    return ExecutionSpanRef(
        span_id=span.span_id,
        parent_span_id=span.parent_span_id,
        kind=AgentSemanticKind(span.kind).value,
        name=span.name,
        status=AgentSemanticStatus(span.status).value,
    )


_STAGE_ATTRIBUTE_KEYS = (
    "tool_name", "tool_call_id", "model", "provider", "call_id",
    "attempt_id", "request_id", "target_span_id", "decision",
    "business_stage", "stage_name",
)
_GUARDRAIL_LABELS = {
    "security_decision": "安全决策",
    "permission": "权限拒绝",
    "hook": "Hook 校验",
    "middleware": "Middleware 校验",
    "acceptance": "验收评估",
}
_MEMORY_LABELS = {
    "load": "记忆加载",
    "search": "记忆检索",
    "write": "记忆写入",
    "candidate": "记忆候选",
    "forget": "记忆删除",
    "governance": "记忆治理",
}
_TERMINAL_FLOW_STATUS = {
    "run_finished": "succeeded",
    "run_failed": "failed",
    "run_cancelled": "cancelled",
}


@dataclass
class _FlowAccumulator:
    name: str = ""
    workflow_id: str = ""
    task_id: str = ""
    task_type: str = ""
    entries: list[AgentSemanticSpan] = field(default_factory=list)
    stages: list[BusinessFlowStage] = field(default_factory=list)
    turn_ids: list[str] = field(default_factory=list)
    statuses: list[str] = field(default_factory=list)
    attributes: dict[str, object] = field(default_factory=dict)
    entry_span_ids: list[str] = field(default_factory=list)


def build_business_flow_report(
    trace: AgentSemanticTrace,
    events: Iterable[EventEnvelope] = (),
    *,
    session_id: str = "",
    run_id: str = "",
) -> BusinessFlowReport:
    """Project semantic ENTRY (turn) subtrees into business flows.

    A business flow is a read-only view over semantic spans; it does not add
    spans, mutate events, or change the canonical RUN → ENTRY tree. Every
    ENTRY becomes one flow, unless ``business_flow_id`` is explicitly carried
    by workflow metadata, in which case matching turns are grouped together.
    """
    ordered_events = tuple(sorted(events, key=lambda item: item.sequence))
    spans = tuple(sorted(
        trace.spans, key=lambda item: (item.started_at, item.span_id)))
    entries = [
        span for span in spans
        if AgentSemanticKind(span.kind) is AgentSemanticKind.ENTRY
    ]
    resolved_session = session_id or trace.session_id or next(
        (item.session_id for item in ordered_events if item.session_id), "")
    resolved_run = run_id or next(
        (item.run_id for item in ordered_events if item.run_id), "")
    if not entries:
        return BusinessFlowReport(
            session_id=resolved_session,
            run_id=resolved_run,
            metadata={
                "event_count": len(ordered_events),
                "entry_count": 0,
            },
        )
    by_id = {span.span_id: span for span in spans}
    children: dict[str, list[AgentSemanticSpan]] = {}
    for span in spans:
        parent = span.parent_span_id
        if parent and parent != span.span_id:
            children.setdefault(parent, []).append(span)
    events_by_id = {
        event.event_id: event for event in ordered_events if event.event_id
    }
    stage_names = {
        event.event_id: name
        for event in ordered_events
        if (name := str(
            event.payload.get("business_stage")
            or event.payload.get("stage_name")
            or "").strip())
    }
    grouped: dict[str, _FlowAccumulator] = {}
    for entry in entries:
        descendants = _descendants(entry, children)
        workflow = next(
            (item for item in descendants
             if AgentSemanticKind(item.kind) is AgentSemanticKind.WORKFLOW),
            None,
        )
        workflow_attrs = dict(workflow.attributes) if workflow else {}
        started_event = next(
            (events_by_id[eid] for eid in entry.source_event_ids
             if eid in events_by_id
             and events_by_id[eid].name == "run_started"),
            None,
        )
        if not workflow_attrs and started_event is not None:
            raw_workflow = started_event.payload.get("workflow")
            if isinstance(raw_workflow, Mapping):
                workflow_attrs = dict(raw_workflow)
        payload = dict(started_event.payload) if started_event else {}
        turn_id = str(
            entry.attributes.get("turn_id")
            or (started_event.turn_id if started_event else "")
            or "").strip()
        explicit_flow_id = str(
            workflow_attrs.get("business_flow_id")
            or workflow_attrs.get("flow_id")
            or payload.get("business_flow_id")
            or "").strip()
        flow_id = (
            f"{resolved_run or trace.trace_id}:{explicit_flow_id}"
            if explicit_flow_id else
            f"{resolved_run or trace.trace_id}:turn:{turn_id or entry.span_id}"
        )
        workflow_id = str(
            workflow_attrs.get("id")
            or workflow_attrs.get("workflow_id")
            or "").strip()
        workflow_title = str(
            workflow_attrs.get("title")
            or workflow_attrs.get("name")
            or "").strip()
        flow_name = workflow_title or workflow_id or (
            f"Turn {turn_id}" if turn_id else "Agent turn")
        task_id = str(
            entry.attributes.get("task_id")
            or payload.get("task_id")
            or workflow_attrs.get("task_id")
            or "").strip()
        task_type = str(workflow_attrs.get("task_type") or "").strip()
        status = _entry_flow_status(entry, events_by_id)
        stages = tuple(
            _business_stage(span, stage_names)
            for span in descendants
            if span.role is AgentSemanticRole.OPERATION
        )
        accumulator = grouped.setdefault(flow_id, _FlowAccumulator())
        accumulator.entries.append(entry)
        accumulator.stages.extend(stages)
        if not accumulator.name:
            accumulator.name = flow_name
        if not accumulator.workflow_id:
            accumulator.workflow_id = workflow_id
        if not accumulator.task_id:
            accumulator.task_id = task_id
        if not accumulator.task_type:
            accumulator.task_type = task_type
        if turn_id and turn_id not in accumulator.turn_ids:
            accumulator.turn_ids.append(turn_id)
        accumulator.statuses.append(status)
        if entry.span_id not in accumulator.entry_span_ids:
            accumulator.entry_span_ids.append(entry.span_id)
        if workflow_id and "workflow_id" not in accumulator.attributes:
            accumulator.attributes["workflow_id"] = workflow_id
        for key in ("version", "confidence", "definition_hash"):
            if key in workflow_attrs and key not in accumulator.attributes:
                accumulator.attributes[key] = workflow_attrs[key]
        if explicit_flow_id:
            accumulator.attributes["explicit_business_flow_id"] = explicit_flow_id
    flows: list[BusinessFlow] = []
    for flow_id, accumulator in grouped.items():
        stage_map: dict[str, BusinessFlowStage] = {}
        for stage in accumulator.stages:
            stage_map.setdefault(stage.stage_id, stage)
        ordered_stages = tuple(sorted(
            stage_map.values(),
            key=lambda item: (item.started_at, item.stage_id),
        ))
        started_at = min(
            (item.started_at for item in accumulator.entries
             if item.started_at > 0),
            default=0.0,
        )
        ended_at = max(
            (item.ended_at for item in accumulator.entries), default=0.0)
        attributes = {
            **dict(accumulator.attributes),
            "entry_count": len(accumulator.entries),
            "entry_span_ids": list(accumulator.entry_span_ids),
            "source_trace_id": trace.trace_id,
        }
        flows.append(BusinessFlow(
            flow_id=flow_id,
            name=accumulator.name,
            session_id=resolved_session,
            run_id=resolved_run,
            trace_id=trace.trace_id,
            turn_id=(
                accumulator.turn_ids[0] if accumulator.turn_ids else ""),
            turn_ids=tuple(accumulator.turn_ids),
            workflow_id=accumulator.workflow_id,
            task_id=accumulator.task_id,
            task_type=accumulator.task_type,
            status=_combined_flow_status(accumulator.statuses),
            started_at=started_at,
            ended_at=ended_at,
            stages=ordered_stages,
            attributes=attributes,
        ))
    flows.sort(key=lambda item: (item.started_at, item.flow_id))
    return BusinessFlowReport(
        session_id=resolved_session,
        run_id=resolved_run,
        flows=tuple(flows),
        metadata={
            "event_count": len(ordered_events),
            "entry_count": len(entries),
            "flow_count": len(flows),
            "stage_policy": "semantic_leaf_operations",
            "stage_override_keys": ["business_stage", "stage_name"],
        },
    )


def _descendants(
    root: AgentSemanticSpan,
    children: Mapping[str, list[AgentSemanticSpan]],
) -> tuple[AgentSemanticSpan, ...]:
    output: list[AgentSemanticSpan] = []
    stack = list(reversed(children.get(root.span_id, [])))
    seen = {root.span_id}
    while stack:
        span = stack.pop()
        if span.span_id in seen:
            continue
        seen.add(span.span_id)
        output.append(span)
        stack.extend(reversed(children.get(span.span_id, [])))
    return tuple(output)


def _entry_flow_status(
    entry: AgentSemanticSpan,
    events_by_id: Mapping[str, EventEnvelope],
) -> str:
    for event_id in reversed(entry.source_event_ids):
        event = events_by_id.get(event_id)
        if event is not None and event.name in _TERMINAL_FLOW_STATUS:
            return _TERMINAL_FLOW_STATUS[event.name]
    value = AgentSemanticStatus(entry.status).value
    return "running" if value == "unknown" else value


def _combined_flow_status(statuses: Sequence[str]) -> str:
    values = {str(item or "").strip().lower() for item in statuses}
    for candidate in ("failed", "denied", "cancelled", "interrupted",
                      "waiting", "running", "succeeded"):
        if candidate in values:
            return candidate
    return values.pop() if values else "unknown"


def _business_stage(
    span: AgentSemanticSpan,
    stage_names: Mapping[str, str],
) -> BusinessFlowStage:
    attrs = dict(span.attributes)
    explicit = ""
    for event_id in span.source_event_ids:
        if stage_names.get(event_id):
            explicit = stage_names[event_id]
            break
    explicit = explicit or str(
        attrs.get("business_stage") or attrs.get("stage_name") or "").strip()
    name = explicit or _default_stage_name(span, attrs)
    stage_attributes = {
        key: attrs[key] for key in _STAGE_ATTRIBUTE_KEYS if key in attrs
    }
    if span.subtype:
        stage_attributes["subtype"] = span.subtype
    return BusinessFlowStage(
        stage_id=span.span_id,
        span_id=span.span_id,
        name=name,
        kind=AgentSemanticKind(span.kind).value,
        role=span.role.value,
        subtype=span.subtype,
        status=AgentSemanticStatus(span.status).value,
        started_at=span.started_at,
        ended_at=span.ended_at,
        input_summary=span.input_summary,
        output_summary=span.output_summary,
        error=span.error,
        attributes=stage_attributes,
    )


def _default_stage_name(
    span: AgentSemanticSpan,
    attrs: Mapping[str, object],
) -> str:
    kind = AgentSemanticKind(span.kind)
    if kind is AgentSemanticKind.LLM:
        model = str(
            attrs.get("model") or attrs.get("requested_model") or "").strip()
        return f"模型调用 · {model}" if model else "模型调用"
    if kind is AgentSemanticKind.TOOL:
        tool_name = str(
            attrs.get("tool_name")
            or span.name.removeprefix("execute_tool ")
        ).strip()
        return f"工具调用 · {tool_name}" if tool_name else "工具调用"
    if kind is AgentSemanticKind.RETRIEVAL:
        return "知识检索"
    if kind is AgentSemanticKind.MEMORY:
        return _MEMORY_LABELS.get(span.subtype, "记忆操作")
    if kind is AgentSemanticKind.GUARDRAIL:
        return _GUARDRAIL_LABELS.get(span.subtype, span.name or "策略校验")
    if kind is AgentSemanticKind.COMPACTION:
        return "上下文压缩"
    if kind is AgentSemanticKind.HITL:
        if span.subtype == "approval":
            if "request" in span.name.lower():
                return "等待审批"
            if "resolv" in span.name.lower():
                return "审批确认"
            return "审批"
        if span.subtype == "user_input":
            if "request" in span.name.lower():
                return "等待用户输入"
            if "resolv" in span.name.lower():
                return "用户输入完成"
            return "用户输入"
        return "人工交互"
    if kind is AgentSemanticKind.INTERRUPT:
        return "中断处理"
    return span.name or kind.value


__all__ = ["build_business_flow_report"]
