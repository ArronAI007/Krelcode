"""Project canonical execution facts into a read-only health report."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence

from ..contracts.agent_semantics import (
    AgentSemanticKind,
    AgentSemanticSpan,
    AgentSemanticStatus,
    AgentSemanticTrace,
)
from ..contracts.execution_health import (
    ExecutionEfficiency,
    ExecutionFailure,
    ExecutionHealthReport,
    ExecutionKindHealth,
    ExecutionLatency,
    ExecutionResult,
    ExecutionSpanRef,
    ModelAttemptPerformance,
    ModelPerformance,
    UsageProjection,
    VisibleOutputObservation,
)
from ..contracts.outcome import BusinessOutcome, OutcomeStatus
from .models import EventEnvelope
from .semantic_state import semantic_event_time


_FAILURE_STATUSES = {
    AgentSemanticStatus.FAILED,
    AgentSemanticStatus.DENIED,
}
_PROGRESS_EVENTS = {
    "approval_requested",
    "progress_updated",
    "tool_call_started",
    "tool_progress",
    "user_input_requested",
}
_SUBSTANTIVE_EVENTS = {
    "llm_stream_delta",
    "run_finished",
    "tool_output_delta",
}


def build_execution_health(
    trace: AgentSemanticTrace,
    *,
    events: Iterable[EventEnvelope] = (),
    visible_outputs: Iterable[VisibleOutputObservation] = (),
    business_outcome: BusinessOutcome | None = None,
    session_usage: UsageProjection | None = None,
    request_started_at: float = 0.0,
) -> ExecutionHealthReport:
    """Build a deterministic report without modifying source observations."""

    ordered_events = tuple(sorted(events, key=lambda item: item.sequence))
    spans = tuple(sorted(
        trace.spans,
        key=lambda item: (item.started_at, item.span_id),
    ))
    by_id = {item.span_id: item for item in spans}
    attempts = _attempts(spans)
    start = _request_start(spans, request_started_at)
    end = _request_end(spans)
    first_failure = _first_failure(spans, by_id)
    runtime_status = _runtime_status(spans, ordered_events)
    return ExecutionHealthReport(
        run_id=_trace_run_id(trace, spans),
        trace_id=trace.trace_id,
        session_id=trace.session_id,
        span_count=len(spans),
        kind_health=_kind_health(spans),
        result=ExecutionResult(
            runtime_status=runtime_status,
            business_status=(
                OutcomeStatus(business_outcome.status).value
                if business_outcome is not None else ""
            ),
            business_accepted=(
                business_outcome.user_feedback.accepted
                if (
                    business_outcome is not None
                    and business_outcome.user_feedback is not None
                )
                else (
                    OutcomeStatus(business_outcome.status)
                    is OutcomeStatus.SUCCESS
                    if business_outcome is not None else None
                )
            ),
            outcome_id=(
                business_outcome.outcome_id
                if business_outcome is not None else ""
            ),
            first_failure=first_failure,
        ),
        latency=_latency(
            spans,
            attempts,
            ordered_events,
            visible_outputs,
            start,
            end,
        ),
        model_performance=_model_performance(attempts),
        usage=_usage_projection(
            attempts,
            scope="run",
            owner_id=_trace_run_id(trace, spans),
            owner_name="run",
        ),
        agent_usage=_agent_usage(spans, attempts, by_id),
        session_usage=session_usage,
        efficiency=_efficiency(spans),
        metadata={
            "read_only_projection": True,
            "source": "agent_semantic_trace",
            "runtime_and_business_status_are_separate": True,
            "metric_label_policy": "run_identifiers_are_not_metric_labels",
            "event_sequence_gaps": _sequence_gaps(ordered_events),
            "attempt_count": len(attempts),
            "request_started_at": start,
            "request_ended_at": end,
        },
    )


def build_session_usage(
    traces: Sequence[AgentSemanticTrace],
    *,
    session_id: str = "",
) -> UsageProjection:
    """Deduplicate LLM attempts across every trace in one session."""

    unique: dict[str, AgentSemanticSpan] = {}
    for trace in traces:
        for span in _attempts(trace.spans):
            key = _attempt_id(span) or (
                f"{trace.trace_id}:{span.span_id}")
            unique.setdefault(key, span)
    return _usage_projection(
        tuple(unique.values()),
        scope="session",
        owner_id=session_id or _session_id(traces),
        owner_name="session",
        metadata={
            "deduplication": "attempt_id",
            "trace_count": len({item.trace_id for item in traces}),
            "includes_subagents": True,
        },
    )


def _kind_health(
    spans: Sequence[AgentSemanticSpan],
) -> tuple[ExecutionKindHealth, ...]:
    grouped: dict[AgentSemanticKind, list[AgentSemanticSpan]] = defaultdict(list)
    for span in spans:
        grouped[AgentSemanticKind(span.kind)].append(span)
    output: list[ExecutionKindHealth] = []
    for kind in AgentSemanticKind:
        values = grouped.get(kind, [])
        if not values:
            continue
        durations = [
            duration for item in values
            if (duration := _duration_ms(item)) is not None
        ]
        statuses = Counter(
            AgentSemanticStatus(item.status).value for item in values)
        output.append(ExecutionKindHealth(
            kind=kind.value,
            span_count=len(values),
            succeeded_count=statuses["succeeded"],
            failed_count=statuses["failed"],
            denied_count=statuses["denied"],
            interrupted_count=statuses["interrupted"],
            cancelled_count=statuses["cancelled"],
            waiting_count=statuses["waiting"],
            started_count=statuses["started"],
            unknown_count=statuses["unknown"],
            timeout_count=sum(1 for item in values if _is_timeout(item)),
            duration_p50_ms=_percentile(durations, 0.50),
            duration_p95_ms=_percentile(durations, 0.95),
            duration_p99_ms=_percentile(durations, 0.99),
        ))
    return tuple(output)


def _first_failure(
    spans: Sequence[AgentSemanticSpan],
    by_id: Mapping[str, AgentSemanticSpan],
) -> ExecutionFailure | None:
    candidates = [
        item for item in spans
        if AgentSemanticStatus(item.status) in _FAILURE_STATUSES
    ]
    if not candidates:
        return None
    failure = min(candidates, key=lambda item: (
        item.started_at, item.span_id))
    propagation: list[ExecutionSpanRef] = []
    current: AgentSemanticSpan | None = failure
    while current is not None:
        propagation.append(_ref(current))
        current = by_id.get(current.parent_span_id)
    continued = any(
        item.span_id != failure.span_id
        and item.started_at > failure.started_at
        and AgentSemanticKind(item.kind) in {
            AgentSemanticKind.AGENT,
            AgentSemanticKind.LLM,
            AgentSemanticKind.STEP,
            AgentSemanticKind.TOOL,
        }
        for item in spans
    )
    return ExecutionFailure(
        span_id=failure.span_id,
        kind=AgentSemanticKind(failure.kind).value,
        name=failure.name,
        status=AgentSemanticStatus(failure.status).value,
        error_kind=_error_kind(failure),
        failure_origin=str(
            failure.attributes.get("failure_origin") or ""),
        is_timeout=_is_timeout(failure),
        occurred_at=failure.started_at,
        propagation=tuple(propagation),
        continued_after_failure=continued,
    )


def _runtime_status(
    spans: Sequence[AgentSemanticSpan],
    events: Sequence[EventEnvelope],
) -> str:
    entries = [
        item for item in spans
        if AgentSemanticKind(item.kind) is AgentSemanticKind.ENTRY
    ]
    if entries:
        return AgentSemanticStatus(entries[-1].status).value
    if events:
        terminal = events[-1].name
        if terminal == "run_finished":
            return AgentSemanticStatus.SUCCEEDED.value
        if terminal == "run_cancelled":
            return AgentSemanticStatus.CANCELLED.value
        if terminal == "run_failed":
            return AgentSemanticStatus.FAILED.value
    return AgentSemanticStatus.UNKNOWN.value


def _latency(
    spans: Sequence[AgentSemanticSpan],
    attempts: Sequence[AgentSemanticSpan],
    events: Sequence[EventEnvelope],
    visible_outputs: Iterable[VisibleOutputObservation],
    start: float,
    end: float,
) -> ExecutionLatency:
    explicit = tuple(visible_outputs)
    client_progress = [
        item.observed_at for item in explicit if item.kind == "progress"]
    client_substantive = [
        item.observed_at for item in explicit
        if item.kind == "substantive"
    ]
    progress_candidates = list(client_progress)
    substantive_candidates = list(client_substantive)
    for event in events:
        if event.name in _PROGRESS_EVENTS:
            progress_candidates.append(semantic_event_time(event))
        if event.name in _SUBSTANTIVE_EVENTS and _has_visible_content(event):
            substantive_candidates.append(semantic_event_time(event))
    progress = _first_after(progress_candidates, start)
    substantive = _first_after(substantive_candidates, start)
    model_ttft = _first_model_ttft(attempts, start, end)
    client_used = (
        progress in client_progress or substantive in client_substantive)
    event_stream_used = (
        (
            progress is not None
            and progress not in client_progress
        )
        or (
            substantive is not None
            and substantive not in client_substantive
        )
    )
    basis = (
        "client_ack+event_stream"
        if client_used and event_stream_used
        else "client_ack"
        if client_used
        else "user_facing_event_stream"
        if event_stream_used
        else "unknown"
    )
    visible_after_model = None
    if substantive is not None and model_ttft is not None:
        visible_after_model = max(0.0, (substantive - start) * 1000.0
                                  - model_ttft)
    return ExecutionLatency(
        request_ms=(
            max(0.0, (end - start) * 1000.0)
            if start > 0 and end > 0 else None
        ),
        first_visible_progress_ms=(
            max(0.0, (progress - start) * 1000.0)
            if progress is not None and start > 0 else None
        ),
        first_substantive_output_ms=(
            max(0.0, (substantive - start) * 1000.0)
            if substantive is not None and start > 0 else None
        ),
        model_ttft_ms=model_ttft,
        visible_after_model_ttft_ms=visible_after_model,
        visibility_basis=basis,
    )


def _model_performance(
    attempts: Sequence[AgentSemanticSpan],
) -> ModelPerformance:
    values: list[ModelAttemptPerformance] = []
    for attempt in attempts:
        attrs = attempt.attributes
        output_tokens = _int(attrs.get("output_tokens"))
        first_token = _float(attrs.get("first_token_at"))
        finished = _float(
            attrs.get("normal_finished_at")
            or attrs.get("finished_at")
            or attempt.ended_at)
        ttft = _float(
            attrs.get("ttft_ms")
            or (
                (first_token - attempt.started_at) * 1000.0
                if first_token > 0 and attempt.started_at > 0 else 0.0
            ))
        generation_ms = (
            max(0.0, (finished - first_token) * 1000.0)
            if first_token > 0 and finished > first_token else None
        )
        tpot = (
            generation_ms / (output_tokens - 1)
            if generation_ms is not None and output_tokens > 1 else None
        )
        throughput = (
            output_tokens / (generation_ms / 1000.0)
            if generation_ms is not None and generation_ms > 0
            and output_tokens > 0 else None
        )
        values.append(ModelAttemptPerformance(
            call_id=str(attrs.get("call_id") or ""),
            attempt_id=_attempt_id(attempt),
            provider=str(attrs.get("provider") or ""),
            model=str(attrs.get("model") or ""),
            ttft_ms=ttft if ttft > 0 else None,
            generation_duration_ms=generation_ms,
            tpot_ms=tpot,
            output_tokens_per_second=throughput,
            output_tokens=output_tokens,
            provider_request_id=str(
                attrs.get("provider_request_id") or ""),
            upstream_http_status=_int(
                attrs.get("upstream_http_status")),
            failure_origin=str(attrs.get("failure_origin") or ""),
            basis=(
                "provider_timestamps"
                if first_token > 0 and finished > first_token
                else "ttft_and_attempt_duration"
                if ttft > 0 else "unknown"
            ),
        ))
    ttfts = [
        item.ttft_ms for item in values if item.ttft_ms is not None]
    tpots = [
        item.tpot_ms for item in values if item.tpot_ms is not None]
    throughputs = [
        item.output_tokens_per_second for item in values
        if item.output_tokens_per_second is not None
    ]
    return ModelPerformance(
        attempt_count=len(values),
        ttft_p50_ms=_percentile(ttfts, 0.5),
        tpot_p50_ms=_percentile(tpots, 0.5),
        output_tokens_per_second_p50=_percentile(throughputs, 0.5),
        attempts=tuple(values),
    )


def _usage_projection(
    attempts: Sequence[AgentSemanticSpan],
    *,
    scope: str,
    owner_id: str,
    owner_name: str,
    metadata: Mapping[str, object] | None = None,
) -> UsageProjection:
    deduped: dict[str, AgentSemanticSpan] = {}
    for attempt in attempts:
        key = _attempt_id(attempt) or attempt.span_id
        deduped.setdefault(key, attempt)
    values = tuple(deduped.values())
    known = [item for item in values if _usage_known(item)]
    cost_known = [item for item in values if _cost_known(item)]
    input_tokens = sum(_int(item.attributes.get("input_tokens")) for item in known)
    output_tokens = sum(
        _int(item.attributes.get("output_tokens")) for item in known)
    cache_read = sum(
        _int(item.attributes.get("cache_read_tokens")) for item in known)
    cache_creation = sum(
        _int(item.attributes.get("cache_creation_tokens")) for item in known)
    return UsageProjection(
        scope=scope,
        owner_id=owner_id,
        owner_name=owner_name,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        total_tokens=input_tokens + output_tokens,
        actual_cost_usd=sum(
            _float(item.attributes.get("actual_cost_usd"))
            for item in cost_known
        ),
        attempt_count=len(values),
        usage_known_attempts=len(known),
        cost_known_attempts=len(cost_known),
        complete=(
            bool(values)
            and len(known) == len(values)
            and len(cost_known) == len(values)
        ),
        attempt_ids=tuple(deduped),
        metadata={
            "attribution": (
                "nearest_agent_own" if scope == "agent" else
                "deduplicated_attempt_tree"
            ),
            "includes_subagents": scope == "session",
            "unknown_usage_attempts": len(values) - len(known),
            "unknown_cost_attempts": len(values) - len(cost_known),
            "usage_sources": _distinct(
                item.attributes.get("usage_source") for item in values),
            "settlement_statuses": _distinct(
                item.attributes.get("settlement_status") for item in values),
            "price_versions": _distinct(
                item.attributes.get("price_version") for item in values),
            "providers": _distinct(
                item.attributes.get("provider") for item in values),
            "models": _distinct(
                item.attributes.get("model") for item in values),
            **dict(metadata or {}),
        },
    )


def _agent_usage(
    spans: Sequence[AgentSemanticSpan],
    attempts: Sequence[AgentSemanticSpan],
    by_id: Mapping[str, AgentSemanticSpan],
) -> tuple[UsageProjection, ...]:
    groups: dict[str, list[AgentSemanticSpan]] = defaultdict(list)
    for attempt in attempts:
        owner = _nearest_agent(attempt, by_id)
        groups[owner.span_id if owner is not None else ""].append(attempt)
    output: list[UsageProjection] = []
    for agent in [
        item for item in spans
        if AgentSemanticKind(item.kind) is AgentSemanticKind.AGENT
    ]:
        output.append(_usage_projection(
            groups.get(agent.span_id, []),
            scope="agent",
            owner_id=agent.span_id,
            owner_name=agent.name,
            metadata={"agent_role": agent.attributes.get("agent_role", "")},
        ))
    return tuple(output)


def _efficiency(spans: Sequence[AgentSemanticSpan]) -> ExecutionEfficiency:
    by_kind: dict[AgentSemanticKind, list[AgentSemanticSpan]] = defaultdict(list)
    for span in spans:
        by_kind[AgentSemanticKind(span.kind)].append(span)
    tool_signatures = [
        (
            str(item.attributes.get("tool_name") or ""),
            _canonical(item.attributes.get("arguments")),
        )
        for item in by_kind[AgentSemanticKind.TOOL]
        if item.attributes.get("arguments_captured", True) is not False
    ]
    failures = [
        item for item in spans
        if AgentSemanticStatus(item.status) in _FAILURE_STATUSES
    ]
    failure_signatures = [
        (
            AgentSemanticKind(item.kind).value,
            item.name,
            _error_kind(item),
        )
        for item in failures
    ]
    attempts = by_kind[AgentSemanticKind.LLM]
    retries = sum(
        1 for item in attempts if _int(item.attributes.get("attempt_index")) > 0)
    fallbacks = sum(
        1 for item in attempts
        if "fallback" in str(
            item.attributes.get("recovery_action") or "").lower()
        or "fallback" in str(
            item.attributes.get("switch_reason") or "").lower()
    )
    hitl = by_kind[AgentSemanticKind.HITL]
    approval_wait = sum(
        value for item in hitl if (value := _duration_ms(item)) is not None)
    return ExecutionEfficiency(
        step_count=len(by_kind[AgentSemanticKind.STEP]),
        llm_attempt_count=len(attempts),
        tool_call_count=len(by_kind[AgentSemanticKind.TOOL]),
        retrieval_count=len(by_kind[AgentSemanticKind.RETRIEVAL]),
        memory_count=len(by_kind[AgentSemanticKind.MEMORY]),
        compaction_count=len(by_kind[AgentSemanticKind.COMPACTION]),
        hitl_count=len(hitl),
        guardrail_denial_count=sum(
            1 for item in by_kind[AgentSemanticKind.GUARDRAIL]
            if AgentSemanticStatus(item.status) is AgentSemanticStatus.DENIED
        ),
        interrupt_count=len(by_kind[AgentSemanticKind.INTERRUPT]),
        llm_retry_count=retries,
        llm_fallback_count=fallbacks,
        tool_failure_count=sum(
            1 for item in by_kind[AgentSemanticKind.TOOL]
            if AgentSemanticStatus(item.status) is AgentSemanticStatus.FAILED
        ),
        duplicate_tool_call_count=(
            len(tool_signatures) - len(set(tool_signatures))
        ),
        repeated_failure_count=(
            len(failure_signatures) - len(set(failure_signatures))
        ),
        approval_wait_ms=approval_wait,
    )


def _attempts(
    spans: Sequence[AgentSemanticSpan],
) -> tuple[AgentSemanticSpan, ...]:
    return tuple(
        item for item in spans
        if AgentSemanticKind(item.kind) is AgentSemanticKind.LLM
    )


def _nearest_agent(
    span: AgentSemanticSpan,
    by_id: Mapping[str, AgentSemanticSpan],
) -> AgentSemanticSpan | None:
    parent_id = span.parent_span_id
    visited: set[str] = set()
    while parent_id and parent_id not in visited:
        visited.add(parent_id)
        parent = by_id.get(parent_id)
        if parent is None:
            return None
        if AgentSemanticKind(parent.kind) is AgentSemanticKind.AGENT:
            return parent
        parent_id = parent.parent_span_id
    return None


def _trace_run_id(
    trace: AgentSemanticTrace,
    spans: Sequence[AgentSemanticSpan],
) -> str:
    for span in spans:
        value = str(span.attributes.get("run_id") or "")
        if value:
            return value
    parts = trace.trace_id.split(":")
    return parts[1] if len(parts) > 1 else ""


def _session_id(traces: Sequence[AgentSemanticTrace]) -> str:
    return next((item.session_id for item in traces if item.session_id), "")


def _request_start(
    spans: Sequence[AgentSemanticSpan],
    fallback: float,
) -> float:
    starts = [
        item.started_at for item in spans
        if AgentSemanticKind(item.kind) is AgentSemanticKind.ENTRY
        and item.started_at > 0
    ]
    return min(starts) if starts else max(0.0, root_start(spans, fallback))


def root_start(
    spans: Sequence[AgentSemanticSpan],
    fallback: float = 0.0,
) -> float:
    starts = [item.started_at for item in spans if item.started_at > 0]
    return min(starts) if starts else max(0.0, fallback)


def _request_end(spans: Sequence[AgentSemanticSpan]) -> float:
    entries = [
        item.ended_at for item in spans
        if AgentSemanticKind(item.kind) is AgentSemanticKind.ENTRY
        and item.ended_at > 0
    ]
    return max(entries) if entries else max(
        (item.ended_at for item in spans), default=0.0)


def _first_model_ttft(
    attempts: Sequence[AgentSemanticSpan],
    start: float,
    end: float,
) -> float | None:
    candidates: list[tuple[float, float]] = []
    for item in attempts:
        ttft = _float(item.attributes.get("ttft_ms"))
        observed_at = (
            _float(item.attributes.get("first_token_at")) or item.ended_at)
        if ttft > 0 and (start <= 0 or observed_at >= start) and (
            end <= 0 or observed_at <= end
        ):
            candidates.append((item.started_at, ttft))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def _first_after(values: Iterable[float], start: float) -> float | None:
    eligible = [
        value for value in values
        if value > 0 and (start <= 0 or value >= start)
    ]
    return min(eligible) if eligible else None


def _has_visible_content(event: EventEnvelope) -> bool:
    if event.name == "llm_stream_delta":
        return bool(str(event.payload.get("text") or ""))
    if event.name == "tool_output_delta":
        return bool(str(event.payload.get("text") or ""))
    if event.name == "run_finished":
        return bool(str(event.payload.get("text") or ""))
    return True


def _duration_ms(span: AgentSemanticSpan) -> float | None:
    return span.duration_ms


def _is_timeout(span: AgentSemanticSpan) -> bool:
    text = " ".join((
        span.error,
        _error_kind(span),
        str(span.attributes.get("status") or ""),
        str(span.attributes.get("termination") or ""),
    )).lower()
    return "timeout" in text or "deadline" in text


def _error_kind(span: AgentSemanticSpan) -> str:
    execution = span.attributes.get("execution")
    execution_error = (
        str(execution.get("error_category") or "")
        if isinstance(execution, Mapping) else ""
    )
    return str(
        span.attributes.get("error_kind")
        or span.attributes.get("error_type")
        or execution_error
        or span.error
        or ""
    ).strip()


def _attempt_id(span: AgentSemanticSpan) -> str:
    return str(
        span.attributes.get("attempt_id")
        or span.span_id
    ).strip()


def _usage_known(span: AgentSemanticSpan) -> bool:
    source = str(span.attributes.get("usage_source") or "").lower()
    settlement = str(
        span.attributes.get("settlement_status") or "").lower()
    return bool(
        source
        and source not in {"unknown", "unavailable", "missing"}
        and settlement
        and settlement not in {"unknown", "unknown_hold"}
    )


def _cost_known(span: AgentSemanticSpan) -> bool:
    settlement = str(
        span.attributes.get("settlement_status") or "").lower()
    return bool(
        settlement
        and settlement not in {"unknown", "unknown_hold"}
    )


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


def _distinct(values: Iterable[object]) -> list[str]:
    return sorted({
        text for value in values
        if (text := str(value or "").strip())
    })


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


def _sequence_gaps(events: Sequence[EventEnvelope]) -> int:
    if not events:
        return 0
    expected = events[0].sequence
    gaps = 0
    for event in events:
        if event.sequence != expected:
            gaps += 1
        expected = event.sequence + 1
    return gaps


def _ref(span: AgentSemanticSpan) -> ExecutionSpanRef:
    return ExecutionSpanRef(
        span_id=span.span_id,
        parent_span_id=span.parent_span_id,
        kind=AgentSemanticKind(span.kind).value,
        name=span.name,
        status=AgentSemanticStatus(span.status).value,
    )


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


__all__ = [
    "build_execution_health",
    "build_session_usage",
]
