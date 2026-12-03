"""Small statistics helpers shared by execution-health projections."""


import json
import math
from collections.abc import Iterable, Sequence
from ..contracts.agent_semantics import AgentSemanticKind, AgentSemanticSpan, AgentSemanticStatus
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
