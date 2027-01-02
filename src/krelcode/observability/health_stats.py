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
    SpanHealthScore,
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

SPAN_HEALTH_POLICY_VERSION = "span-health-v1"
_KIND_POLICIES: Mapping[str, Sequence[tuple[str, int]]] = {
    "LLM": (("outcome", 40), ("latency", 25), ("retry", 15), ("usage", 10), ("response", 10)),
    "TOOL": (("outcome", 45), ("safety", 20), ("latency", 15), ("retry", 10), ("evidence", 10)),
    "RETRIEVAL": (("outcome", 35), ("evidence", 25), ("relevance", 20), ("latency", 10), ("index_health", 10)),
    "MEMORY": (("outcome", 30), ("policy", 25), ("metadata", 20), ("latency", 15), ("integrity", 10)),
    "GUARDRAIL": (("outcome", 50), ("policy", 20), ("evidence", 15), ("latency", 15)),
    "HITL": (("outcome", 35), ("wait_time", 30), ("evidence", 20), ("consumption", 15)),
    "COMPACTION": (("outcome", 35), ("compression", 25), ("preservation", 25), ("latency", 15)),
    "INTERRUPT": (("outcome", 60), ("evidence", 20), ("impact", 20)),
    "INFRASTRUCTURE": (("outcome", 60), ("latency", 20), ("evidence", 20)),
}
_DEFAULT_LATENCY_MS = {"LLM": 30_000.0, "TOOL": 60_000.0, "RETRIEVAL": 5_000.0, "MEMORY": 2_000.0, "GUARDRAIL": 1_000.0, "HITL": 300_000.0, "COMPACTION": 30_000.0, "INTERRUPT": 30_000.0, "INFRASTRUCTURE": 10_000.0}
_CONTAINER_KINDS = {AgentSemanticKind.RUN, AgentSemanticKind.ENTRY, AgentSemanticKind.AGENT, AgentSemanticKind.WORKFLOW, AgentSemanticKind.STEP}
def build_span_health_report(trace: AgentSemanticTrace, events: Iterable[EventEnvelope] = ()) -> dict[str, object]:
    """Derive explainable per-span health scores without mutating facts."""
    del events
    spans = tuple(sorted(trace.spans, key=lambda item: (item.started_at, item.span_id)))
    if not spans:
        return {
            "trace_id": trace.trace_id, "session_id": trace.session_id,
            "analysis_level": "span", "policy_version": SPAN_HEALTH_POLICY_VERSION, "span_count": 0,
            "spans": [], "by_span_id": {}, "worst_spans": [],
            "summary": {"healthy": 0, "warning": 0, "degraded": 0, "critical": 0,
                        "average_score": None, "first_failure_span_id": ""},
            "metadata": {"read_only_projection": True, "source": "agent_semantic_trace"},
            "view": {"view_kind": "derived", "schema_version": "span-health-v1", "source": "agent_semantic_trace", "canonical_source": "observability_events", "derived": True, "lossy": False, "authoritative": False, "truncated": False, "event_cursor": 0, "event_count": 0, "filters": {}},
        }
    by_id = {span.span_id: span for span in spans}
    children: dict[str, list[AgentSemanticSpan]] = {}
    for span in spans:
        if span.parent_span_id and span.parent_span_id != span.span_id:
            children.setdefault(span.parent_span_id, []).append(span)
    failed_status = {AgentSemanticStatus.FAILED}
    candidates = [s for s in spans if s.role is AgentSemanticRole.OPERATION
                  and AgentSemanticStatus(s.status) in failed_status]
    if not candidates:
        candidates = [
            s for s in spans if AgentSemanticStatus(s.status) is AgentSemanticStatus.DENIED
            and AgentSemanticKind(s.kind) not in {
                AgentSemanticKind.GUARDRAIL, AgentSemanticKind.HITL,
                AgentSemanticKind.RUN, AgentSemanticKind.ENTRY}]
    if not candidates:
        candidates = [s for s in spans if AgentSemanticStatus(s.status) in failed_status]
    failure_id, propagation_ids = "", set()
    if candidates:
        failure_span = min(candidates, key=lambda item: (item.started_at, item.span_id))
        failure_id = failure_span.span_id
        current: AgentSemanticSpan | None = failure_span
        seen: set[str] = set()
        while current is not None and current.span_id not in seen:
            seen.add(current.span_id)
            propagation_ids.add(current.span_id)
            current = by_id.get(current.parent_span_id)
    baselines = _span_latency_baselines(spans)
    tool_counts: dict[str, int] = {}
    for span in spans:
        if AgentSemanticKind(span.kind) is AgentSemanticKind.TOOL:
            name = str(span.attributes.get("tool_name") or span.name)
            tool_counts[name] = tool_counts.get(name, 0) + 1
    scores: dict[str, SpanHealthScore] = {}
    for span in spans:
        if span.role is AgentSemanticRole.OPERATION:
            scores[span.span_id] = _score_operation_span(
                span, baselines, tool_counts, failure_id, propagation_ids)
    def score_container(span: AgentSemanticSpan) -> SpanHealthScore:
        if span.span_id in scores:
            return scores[span.span_id]
        child_scores = [score_container(child) for child in children.get(span.span_id, [])]
        status_value = AgentSemanticStatus(span.status)
        flags = _container_flags(span, failure_id, propagation_ids)
        if status_value is AgentSemanticStatus.FAILED and AgentSemanticKind(span.kind) in {
                AgentSemanticKind.RUN, AgentSemanticKind.ENTRY}:
            flags.add("terminal_failure")
        if not child_scores:
            value = _outcome_score(span, flags)
            grade = _finalize_grade(value)
            result = SpanHealthScore(
                span_id=span.span_id, kind=AgentSemanticKind(span.kind).value,
                name=span.name, status=status_value.value, score=value,
                grade=grade, severity=_severity_for(value, flags),
                dimensions={"outcome": value}, flags=tuple(sorted(flags)),
                policy_version=SPAN_HEALTH_POLICY_VERSION)
        else:
            values = [item.score for item in child_scores]
            min_child, avg_child = min(values), sum(values) / len(values)
            failure_health = 100.0 - 100.0 * sum(
                item.status in {"failed", "denied"} for item in child_scores) / len(child_scores)
            retry_health = 100.0 - 100.0 * sum(
                "retry" in item.flags for item in child_scores) / len(child_scores)
            value = min(
                min_child * 0.50 + avg_child * 0.25 + failure_health * 0.15 + retry_health * 0.10,
                min_child + 5.0)
            if status_value is AgentSemanticStatus.FAILED: value = min(value, 35.0)
            elif status_value is AgentSemanticStatus.CANCELLED: value = min(value, 55.0)
            for item in child_scores:
                flags.update(flag for flag in item.flags if flag != "first_failure")
            coverage = "partial" if any(item.coverage != "full" for item in child_scores) else "full"
            if coverage != "full": flags.add("coverage_partial")
            result = SpanHealthScore(
                span_id=span.span_id, kind=AgentSemanticKind(span.kind).value,
                name=span.name, status=status_value.value, score=value,
                grade=_finalize_grade(value), severity=_severity_for(value, flags),
                dimensions={"min_child": min_child, "avg_child": avg_child,
                            "failure_health": failure_health, "retry_health": retry_health},
                penalties=tuple(dict(item) for item in (
                    {"code": "container_worst_child", "deduction": round(100.0 - value, 1),
                     "detail": f"min_child={min_child:.1f}"},)),
                flags=tuple(sorted(flags)), coverage=coverage,
                policy_version=SPAN_HEALTH_POLICY_VERSION)
        scores[span.span_id] = result
        return result
    for span in spans:
        if AgentSemanticKind(span.kind) in _CONTAINER_KINDS: score_container(span)
    ordered = [scores[span.span_id] for span in spans if span.span_id in scores]
    worst = sorted(
        (item for item in ordered if AgentSemanticKind(item.kind) not in {
            AgentSemanticKind.RUN, AgentSemanticKind.ENTRY}),
        key=lambda item: (item.score, item.span_id))[:10]
    grades = [item.grade for item in ordered]
    return {
        "trace_id": trace.trace_id, "session_id": trace.session_id,
        "analysis_level": "span", "policy_version": SPAN_HEALTH_POLICY_VERSION, "span_count": len(ordered),
        "spans": [item.to_dict() for item in ordered],
        "by_span_id": {item.span_id: item.to_dict() for item in ordered},
        "worst_spans": [item.to_dict() for item in worst],
        "summary": {
            "healthy": grades.count("healthy"), "warning": grades.count("warning"),
            "degraded": grades.count("degraded"), "critical": grades.count("critical"),
            "average_score": round(sum(item.score for item in ordered) / len(ordered), 1),
            "first_failure_span_id": failure_id,
        },
        "metadata": {"read_only_projection": True, "source": "agent_semantic_trace",
                     "role_aware": True, "container_aggregation": "min_child+avg+failure+retry",
                     "content_free": True},
        "view": {"view_kind": "derived", "schema_version": "span-health-v1", "source": "agent_semantic_trace", "canonical_source": "observability_events", "derived": True, "lossy": False, "authoritative": False, "truncated": False, "event_cursor": 0, "event_count": len(ordered), "filters": {}},
    }
def _span_latency_baselines(spans: Sequence[AgentSemanticSpan]) -> dict[str, float]:
    grouped: dict[str, list[float]] = {}
    for span in spans:
        duration = span.duration_ms
        if duration is not None and duration > 0: grouped.setdefault(_latency_baseline_key(span), []).append(duration)
    return {
        key: (_percentile(values, 0.95) or _DEFAULT_LATENCY_MS.get(key.split(":", 1)[0], 30_000.0))
        for key, values in grouped.items() if len(values) >= 2
    }
def _latency_baseline_key(span: AgentSemanticSpan) -> str:
    kind = AgentSemanticKind(span.kind).value
    if kind == "TOOL": return f"TOOL:{span.attributes.get('tool_name') or span.name}"
    if kind == "LLM": return f"LLM:{span.attributes.get('model') or span.name}"
    return kind
def _latency_score(span: AgentSemanticSpan, baselines: Mapping[str, float], flags: set[str]) -> float:
    duration = span.duration_ms
    kind = AgentSemanticKind(span.kind)
    if duration is None: return 100.0
    if kind in {AgentSemanticKind.GUARDRAIL, AgentSemanticKind.INTERRUPT} and duration <= 1.0: return 100.0
    baseline = (_DEFAULT_LATENCY_MS["HITL"] if kind is AgentSemanticKind.HITL
                else baselines.get(_latency_baseline_key(span))
                or _DEFAULT_LATENCY_MS.get(kind.value, 30_000.0))
    ratio = duration / baseline if baseline > 0 else 0.0
    if ratio > 1.0: flags.add("latency_over_p95")
    if ratio <= 1.0: return 100.0
    if ratio <= 2.0: return 100.0 - (ratio - 1.0) * 25.0
    if ratio <= 4.0: return 75.0 - (ratio - 2.0) * 17.5
    return max(0.0, 40.0 - (ratio - 4.0) * 10.0)
def _outcome_score(span: AgentSemanticSpan, flags: set[str]) -> float:
    status = AgentSemanticStatus(span.status)
    kind = AgentSemanticKind(span.kind)
    if kind is AgentSemanticKind.GUARDRAIL:
        if status is AgentSemanticStatus.DENIED:
            flags.add("policy_denied"); return 90.0
        return 0.0 if status is AgentSemanticStatus.FAILED else (
            60.0 if status is AgentSemanticStatus.WAITING else
            100.0 if status is AgentSemanticStatus.SUCCEEDED else 50.0)
    if kind is AgentSemanticKind.HITL:
        return {AgentSemanticStatus.SUCCEEDED: 100.0, AgentSemanticStatus.WAITING: 50.0,
                AgentSemanticStatus.DENIED: 45.0, AgentSemanticStatus.CANCELLED: 25.0,
                AgentSemanticStatus.FAILED: 25.0}.get(status, 50.0)
    if status is AgentSemanticStatus.SUCCEEDED: return 100.0
    if status in {AgentSemanticStatus.FAILED, AgentSemanticStatus.DENIED}:
        if status is AgentSemanticStatus.DENIED: flags.add("policy_denied")
        return 0.0
    if status in {AgentSemanticStatus.CANCELLED, AgentSemanticStatus.INTERRUPTED}: return 30.0
    if status is AgentSemanticStatus.WAITING: return 60.0
    return 50.0
def _score_operation_span(span: AgentSemanticSpan, baselines: Mapping[str, float],
                          tool_counts: Mapping[str, int], failure_id: str,
                          propagation_ids: set[str]) -> SpanHealthScore:
    kind = AgentSemanticKind(span.kind).value
    flags: set[str] = set()
    coverage = "full"
    if span.span_id == failure_id:
        flags.update({"first_failure", "on_propagation_chain"})
    elif span.span_id in propagation_ids:
        flags.add("on_propagation_chain")
    outcome = _outcome_score(span, flags)
    latency = _latency_score(span, baselines, flags)
    attrs = span.attributes
    dims: dict[str, float] = {"outcome": outcome}
    if kind != "HITL":
        dims["latency"] = latency
    if kind == "LLM":
        attempt_index = _int(attrs.get("attempt_index"))
        if attempt_index > 0: flags.add("retry")
        dims["retry"] = max(0.0, 100.0 - attempt_index * 20.0)
        if "input_tokens" in attrs and "output_tokens" in attrs:
            dims["usage"] = 100.0
        else:
            dims["usage"] = 50.0
            coverage = "partial"
        response = 100.0
        if str(attrs.get("termination") or "").lower() in {"length", "max_tokens", "truncated"}:
            response = 50.0; flags.add("truncated")
        if str(attrs.get("recovery_action") or "").lower() in {"fallback", "model_fallback"}:
            response = min(response, 75.0); flags.add("fallback_used")
        if _int(attrs.get("output_tokens")) == 0 and AgentSemanticStatus(span.status) is AgentSemanticStatus.SUCCEEDED:
            response = min(response, 65.0)
        dims["response"] = response
    elif kind == "TOOL":
        dims["safety"] = _tool_safety_score(span, flags)
        dims["retry"] = _tool_retry_score(span, tool_counts, flags)
        dims["evidence"] = _evidence_score(span)
        execution = attrs.get("execution")
        execution_map = execution if isinstance(execution, Mapping) else {}
        error_kind = str(attrs.get("error_kind") or execution_map.get("error_category") or "").lower()
        if error_kind == "timeout":
            flags.add("timeout"); dims["outcome"] = 0.0
    elif kind == "RETRIEVAL":
        has_evidence = bool(attrs.get("document_ids") or attrs.get("chunk_ids"))
        if AgentSemanticStatus(span.status) is AgentSemanticStatus.SUCCEEDED and not has_evidence:
            flags.add("empty_retrieval"); dims["evidence"] = 50.0
        else:
            dims["evidence"] = 100.0 if (has_evidence or AgentSemanticStatus(span.status) is not AgentSemanticStatus.SUCCEEDED) else 60.0
        score_value = attrs.get("relevance") or attrs.get("score")
        try:
            dims["relevance"] = max(0.0, min(100.0, float(str(score_value)) * 100.0)) if score_value not in (None, "") else 80.0
        except ValueError:
            dims["relevance"] = 80.0
        dims["index_health"] = 40.0 if attrs.get("index_stale") or "stale" in str(attrs.get("status") or "") else 100.0
    elif kind == "MEMORY":
        action = str(attrs.get("action") or attrs.get("status") or AgentSemanticStatus(span.status).value).lower()
        if "blocked" in action or "tombstone" in action or "quarantined" in action:
            flags.add("policy_blocked"); dims["policy"] = 70.0
        else:
            dims["policy"] = 100.0
        operation_name = str(attrs.get("operation") or "").lower()
        if operation_name == "read" or "read_kind" in attrs:
            dims["metadata"] = 100.0 if (attrs.get("source") or attrs.get("read_kind")) else 60.0
        elif "source" in attrs and "confidence" in attrs:
            dims["metadata"] = 100.0
        else:
            dims["metadata"] = 50.0; coverage = "partial"
        manifest = attrs.get("deletion_manifest")
        if isinstance(manifest, Mapping) and str(manifest.get("status") or "") in {"partial", "failed"}:
            flags.add("residual_partial"); dims["integrity"] = 25.0
        else:
            dims["integrity"] = 100.0
    elif kind == "GUARDRAIL":
        dims["policy"] = 30.0 if AgentSemanticStatus(span.status) is AgentSemanticStatus.FAILED else 100.0
        dims["evidence"] = _evidence_score(span)
        if span.subtype == "acceptance" and AgentSemanticStatus(span.status) is AgentSemanticStatus.FAILED: flags.add("acceptance_failed")
    elif kind == "HITL":
        dims["wait_time"] = latency
        dims["evidence"] = 100.0 if (attrs.get("request_id") or span.source_event_ids) else 60.0
        if (span.duration_ms or 0.0) > _DEFAULT_LATENCY_MS["HITL"]: flags.add("waiting_too_long")
        dims["consumption"] = 100.0
        if str(attrs.get("consumption") or "").lower() in {"error", "failed", "duplicate", "unconsumed"}:
            flags.add("approval_consumption_error"); dims["consumption"] = 20.0
    elif kind == "COMPACTION":
        before, after = _float(attrs.get("before_tokens")), _float(attrs.get("after_tokens"))
        if before > 0 and after > 0:
            ratio = after / before
            dims["compression"] = 100.0 if ratio <= 0.8 else 85.0 if ratio <= 1.0 else 50.0
        else:
            dims["compression"] = 80.0
        omitted = _int(attrs.get("omitted_messages") or attrs.get("truncated_messages"))
        if omitted:
            flags.add("context_truncated"); dims["preservation"] = max(20.0, 100.0 - omitted * 20.0)
        else:
            dims["preservation"] = 100.0
    elif kind == "INTERRUPT":
        dims["evidence"] = _evidence_score(span)
        dims["impact"] = 70.0 if AgentSemanticStatus(span.status) is AgentSemanticStatus.INTERRUPTED else 100.0
    else:
        dims["evidence"] = _evidence_score(span)
    weights = _KIND_POLICIES.get(kind, (("outcome", 100),))
    total_weight = sum(weight for _, weight in weights) or 1
    score = sum(dims.get(dim, 100.0) * weight for dim, weight in weights) / total_weight
    if "first_failure" in flags: score = min(score, 29.0)
    if "side_effect_unknown" in flags: score = min(score, 20.0)
    if "residual_partial" in flags: score = min(score, 60.0)
    if coverage != "full": flags.add("coverage_partial")
    penalties = tuple(
        {"code": f"{dim}_below_max",
         "deduction": round((100.0 - value) * weight / total_weight, 1),
         "detail": f"{dim} score {value:.0f}/100"}
        for dim, weight in weights if (value := dims.get(dim, 100.0)) < 100.0)
    return SpanHealthScore(
        span_id=span.span_id, kind=kind, name=span.name,
        status=AgentSemanticStatus(span.status).value, score=round(score, 1),
        grade=_finalize_grade(score), severity=_severity_for(score, flags),
        dimensions={key: round(value, 1) for key, value in dims.items()},
        penalties=penalties, flags=tuple(sorted(flags)), coverage=coverage,
        policy_version=SPAN_HEALTH_POLICY_VERSION)
def _tool_safety_score(span: AgentSemanticSpan, flags: set[str]) -> float:
    attrs = span.attributes
    execution = attrs.get("execution")
    execution_map = execution if isinstance(execution, Mapping) else {}
    status = str(attrs.get("side_effect_status") or execution_map.get("side_effect_status") or "").lower()
    if status == "unknown":
        flags.add("side_effect_unknown"); return 10.0
    if status in {"pending", "compensation_failed"}:
        flags.add("side_effect_pending"); return 35.0
    if status == "committed":
        flags.add("side_effect_committed")
        return 70.0 if AgentSemanticStatus(span.status) is AgentSemanticStatus.FAILED else 100.0
    return 100.0
def _tool_retry_score(span: AgentSemanticSpan, counts: Mapping[str, int], flags: set[str]) -> float:
    name = str(span.attributes.get("tool_name") or span.name)
    count = int(counts.get(name, 1))
    if count > 1:
        flags.add("duplicate_tool_call"); return max(30.0, 100.0 - (count - 1) * 15.0)
    execution = span.attributes.get("execution")
    execution_map = execution if isinstance(execution, Mapping) else {}
    retries = _int(execution_map.get("retry_attempts") or execution_map.get("l1_retry_attempts"))
    if retries > 0:
        flags.add("retry"); return max(20.0, 100.0 - retries * 20.0)
    return 100.0
def _evidence_score(span: AgentSemanticSpan) -> float:
    return 100.0 if span.source_event_ids else 60.0
def _container_flags(span: AgentSemanticSpan, failure_id: str, propagation_ids: set[str]) -> set[str]:
    flags = {"first_failure"} if span.span_id == failure_id else set()
    if span.span_id in propagation_ids: flags.add("on_propagation_chain")
    return flags
def _finalize_grade(score: float) -> str:
    if score >= 85.0: return "healthy"
    if score >= 60.0: return "warning"
    if score >= 30.0: return "degraded"
    return "critical"
def _severity_for(score: float, flags: set[str]) -> str:
    if (score < 30.0 or "first_failure" in flags
            or "terminal_failure" in flags or "side_effect_unknown" in flags): return "critical"
    if score < 60.0: return "degraded"
    if score < 85.0 or "waiting_too_long" in flags: return "warning"
    return "healthy"
__all__ = [
    "SPAN_HEALTH_POLICY_VERSION",
    "build_business_flow_report",
    "build_span_health_report",
]
