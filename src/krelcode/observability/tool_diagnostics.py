"""Project tool intent, policy, environment, execution and OS facts."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from ..contracts.tool import ToolExecutionRuntime
from ..contracts.task_observability import LoopDepthReport
from ..contracts.tool_diagnostics import (
    CommandTerminationFacts,
    EnvironmentStageFact,
    InfrastructureBoundaryFact,
    RuntimeSideEffectRef,
    ToolDiagnosticEvent,
    ToolExecutionDiagnosis,
    ToolExecutionDiagnosisReport,
    ToolExecutionTiming,
)
from .health_stats import _percentile, sequence_gaps
from .models import EventEnvelope


_GUARDRAIL_EVENTS = {
    "security_decision_recorded",
    "permission_denied",
    "hook_triggered",
    "middleware_evaluated",
}
_APPROVAL_EVENTS = {
    "approval_requested",
    "approval_resolved",
}
_INTERRUPT_EVENTS = {
    "interrupt_requested",
    "interrupt_acknowledged",
    "action_interrupted",
}
_FAILURE_STATUSES = {
    "failed",
    "failure",
    "denied",
    "blocked",
    "cancelled",
    "canceled",
    "interrupted",
}


@dataclass
class _ToolState:
    tool_call_id: str
    tool_name: str
    requested_at: float = 0.0
    requested_observed_at: float = 0.0
    start_event_id: str = ""
    completion_event: EventEnvelope | None = None
    events: list[ToolDiagnosticEvent] = field(default_factory=list)
    approval_starts: dict[str, tuple[float, str]] = field(
        default_factory=dict)


def build_tool_execution_diagnosis(
    events: Iterable[EventEnvelope],
    *,
    audit_records: Iterable[Mapping[str, object]] = (),
    audit_chain_valid: bool = False,
    audit_error: str = "",
) -> ToolExecutionDiagnosisReport:
    """Build a deterministic, content-light diagnosis without mutation."""

    ordered = tuple(sorted(events, key=lambda item: item.sequence))
    states: dict[str, _ToolState] = {}
    action_to_tool: dict[str, str] = {}
    approval_to_tool: dict[str, str] = {}
    env_events: dict[str, list[EventEnvelope]] = defaultdict(list)

    for event in ordered:
        payload = event.payload
        tool_call = payload.get("tool_call")
        tool_call = tool_call if isinstance(tool_call, Mapping) else {}
        call_id = str(
            tool_call.get("id")
            or payload.get("tool_call_id")
            or ""
        ).strip()
        tool_name = str(tool_call.get("name") or "").strip()
        if event.name == "tool_call_started" and call_id:
            state = states.setdefault(call_id, _ToolState(
                tool_call_id=call_id,
                tool_name=tool_name,
            ))
            state.tool_name = tool_name or state.tool_name
            state.requested_at = _event_source_time(event)
            state.requested_observed_at = event.observed_at
            state.start_event_id = event.event_id
            state.events.append(_diagnostic_event(
                event, phase="request", status="started"))
            action_id = str(event.action_id or "")
            if action_id:
                action_to_tool[action_id] = call_id
            continue

        if event.name == "tool_call_completed" and call_id:
            state = states.setdefault(call_id, _ToolState(
                tool_call_id=call_id,
                tool_name=tool_name,
            ))
            state.tool_name = tool_name or state.tool_name
            state.completion_event = event
            execution = payload.get("execution")
            execution = execution if isinstance(execution, Mapping) else {}
            state.events.append(_diagnostic_event(
                event,
                phase="execution",
                status=_tool_status(execution, payload),
                duration_ms=_optional_float(
                    execution.get("duration_ms")),
            ))
            action_id = str(execution.get("action_id") or "")
            if action_id:
                action_to_tool[action_id] = call_id
            continue

        if event.name == "action_state_changed":
            action_id = str(payload.get("action_id") or event.action_id or "")
            detail = payload.get("detail")
            detail = detail if isinstance(detail, Mapping) else {}
            call_id = (
                str(detail.get("tool_call_id") or "").strip()
                or action_to_tool.get(action_id, "")
            )
            if call_id:
                candidate = states.get(call_id)
                if candidate is not None:
                    candidate.events.append(_diagnostic_event(
                        event,
                        phase="action",
                        status=str(payload.get("status") or ""),
                    ))
            continue

        if event.name in _APPROVAL_EVENTS:
            request_id = str(
                payload.get("request_id")
                or event.approval_id
                or event.event_id
            )
            if call_id:
                approval_to_tool[request_id] = call_id
            target_call_id = call_id or approval_to_tool.get(request_id, "")
            candidate = states.get(target_call_id)
            if candidate is None:
                continue
            if event.name == "approval_requested":
                candidate.approval_starts[request_id] = (
                    _event_source_time(event), event.event_id)
                candidate.events.append(_diagnostic_event(
                    event,
                    phase="approval",
                    status="waiting",
                ))
            else:
                started, _ = candidate.approval_starts.get(
                    request_id, (0.0, ""))
                ended = _event_source_time(event)
                candidate.events.append(_diagnostic_event(
                    event,
                    phase="approval",
                    status=str(payload.get("decision") or "resolved"),
                    duration_ms=_between_ms(started, ended),
                ))
            continue

        if event.name in _GUARDRAIL_EVENTS:
            if call_id and call_id in states:
                state = states[call_id]
                security = payload.get("security")
                security = (
                    security if isinstance(security, Mapping) else {})
                status = str(
                    payload.get("decision")
                    or security.get("result")
                    or ("denied" if event.name == "permission_denied"
                        else "observed")
                )
                state.events.append(_diagnostic_event(
                    event,
                    phase="guardrail",
                    status=status,
                ))
            continue

        if event.name in _INTERRUPT_EVENTS:
            target = call_id or action_to_tool.get(
                str(payload.get("action_id") or event.action_id or ""), "")
            candidate = states.get(target)
            if candidate is not None:
                candidate.events.append(_diagnostic_event(
                    event,
                    phase="interrupt",
                    status=str(payload.get("status") or event.name),
                ))
            continue

        if event.name == "environment_lifecycle_changed":
            environment_id = str(
                payload.get("environment_id") or "").strip()
            if environment_id:
                env_events[environment_id].append(event)

    audit_values = tuple(audit_records)
    side_effect_by_tool = _side_effects_by_tool(audit_values)
    diagnoses: list[ToolExecutionDiagnosis] = []
    for call_id, state in sorted(
        states.items(),
        key=lambda item: (
            item[1].requested_at or float("inf"), item[0]),
    ):
        completion = state.completion_event
        payload = completion.payload if completion is not None else {}
        execution = payload.get("execution")
        execution = execution if isinstance(execution, Mapping) else {}
        data = payload.get("data")
        data = data if isinstance(data, Mapping) else {}
        diagnostics = payload.get("diagnostics")
        diagnostics = diagnostics if isinstance(diagnostics, Mapping) else {}
        environment = execution.get("environment")
        environment = environment if isinstance(environment, Mapping) else {}
        environment_id = str(
            environment.get("environment_id")
            or environment.get("id")
            or ""
        )
        stages = tuple(
            _environment_stage(value)
            for value in env_events.get(environment_id, ())
        )
        timing = _timing(state, execution, completion)
        status = _tool_status(execution, payload)
        error_category = str(
            execution.get("error_category")
            or diagnostics.get("error_kind")
            or ""
        )
        command = _command_facts(data, payload)
        side_effects = side_effect_by_tool.get(call_id, ())
        boundaries = _infrastructure_boundaries(
            execution, diagnostics, environment)
        first_failure = _first_failure(state.events, status)
        dominant_stage, dominant_ms = _dominant_stage(timing)
        source_event_ids = tuple(dict.fromkeys(
            [state.start_event_id]
            + [
                item.event_id
                for item in state.events
                if item.event_id
            ]
            + ([completion.event_id] if completion is not None else [])
            + [
                event_id
                for stage in stages
                for event_id in stage.source_event_ids
            ]
        ))
        diagnoses.append(ToolExecutionDiagnosis(
            tool_call_id=call_id,
            tool_name=state.tool_name,
            runtime=str(execution.get("runtime") or "unknown"),
            status=status,
            is_error=bool(payload.get("is_error")),
            error_category=error_category,
            timing=timing,
            events=tuple(sorted(
                state.events,
                key=lambda item: (
                    item.source_timestamp, item.observed_at, item.event_id),
            )),
            environment_id=environment_id,
            environment_stages=stages,
            command=command,
            side_effects=side_effects,
            infrastructure_boundaries=boundaries,
            first_failure=first_failure,
            dominant_stage=dominant_stage,
            dominant_stage_ms=dominant_ms,
            source_event_ids=source_event_ids,
        ))

    run_id = next((item.run_id for item in ordered if item.run_id), "")
    trace_id = next((item.trace_id for item in ordered if item.trace_id), "")
    audit_count = sum(
        1 for item in audit_values
        if str(item.get("type") or "") == "runtime_side_effect"
    )
    return ToolExecutionDiagnosisReport(
        run_id=run_id,
        trace_id=trace_id,
        tools=tuple(diagnoses),
        coverage={
            "read_only": True,
            "event_count": len(ordered),
            "event_sequence_gaps": sequence_gaps(ordered),
            "audit_record_count": audit_count,
            "audit_chain_valid": bool(audit_chain_valid),
            "audit_error": str(audit_error or ""),
            "os_side_effects": (
                "verified" if audit_chain_valid and audit_count
                else "unverified" if audit_count
                else "not_recorded"
            ),
            "environment_stage_timing": (
                "recorded"
                if any(item.environment_stages for item in diagnoses)
                else "not_recorded"
            ),
        },
        metadata={
            "source": "tool_events+environment_events+verified_audit",
            "high_cardinality_ids_are_trace_only": True,
            "model_tool_intent_is_not_execution_success": True,
        },
    )


def infrastructure_boundary(
    execution: Mapping[str, object],
    diagnostics: Mapping[str, object] | None = None,
    environment: Mapping[str, object] | None = None,
) -> InfrastructureBoundaryFact | None:
    """Return a boundary only when execution crossed a real runtime edge."""

    runtime = str(execution.get("runtime") or "").strip().lower()
    diagnostics = diagnostics or {}
    environment = environment or {}
    if runtime == ToolExecutionRuntime.MCP.value:
        server = str(
            diagnostics.get("mcp_server")
            or environment.get("mcp_server")
            or ""
        )
        if not server:
            return None
        return InfrastructureBoundaryFact(
            kind="mcp",
            runtime=runtime,
            mcp_server=server,
        )
    if runtime == ToolExecutionRuntime.REMOTE.value:
        return InfrastructureBoundaryFact(
            kind="remote",
            runtime=runtime,
            environment_id=str(
                environment.get("environment_id")
                or environment.get("id")
                or ""
            ),
        )
    if runtime == ToolExecutionRuntime.SANDBOX.value:
        backend = str(
            diagnostics.get("sandbox_backend")
            or environment.get("sandbox_backend")
            or environment.get("backend")
            or ""
        )
        if backend and backend.lower() not in {"none", "local"}:
            return InfrastructureBoundaryFact(
                kind="sandbox",
                runtime=runtime,
                sandbox_backend=backend,
                environment_id=str(
                    environment.get("environment_id")
                    or environment.get("id")
                    or ""
                ),
            )
    return None


def _diagnostic_event(
    event: EventEnvelope,
    *,
    phase: str,
    status: str,
    duration_ms: float | None = None,
) -> ToolDiagnosticEvent:
    payload = event.payload
    attributes: dict[str, object] = {}
    security = payload.get("security")
    security = security if isinstance(security, Mapping) else {}
    for key in (
        "decision", "result", "policy_id", "policy_version",
        "reason_code", "matched_rule_ids", "request_id", "scope",
        "runtime", "error_category", "action_id", "source_provenance",
        "tool_definition",
    ):
        value = payload.get(key)
        if value not in (None, "", (), []):
            attributes[key] = value
    for key in ("decision", "result", "policy_id", "reason_code"):
        value = security.get(key)
        if value not in (None, "", (), []):
            attributes[f"security.{key}"] = value
    return ToolDiagnosticEvent(
        event_id=event.event_id,
        name=event.name,
        phase=phase,
        status=status,
        source_timestamp=_event_source_time(event),
        observed_at=event.observed_at,
        duration_ms=duration_ms,
        attributes=attributes,
    )


def _event_source_time(event: EventEnvelope) -> float:
    return float(
        event.source_timestamp
        or event.observed_at
        or event.timestamp
        or 0.0
    )


def _timing(
    state: _ToolState,
    execution: Mapping[str, object],
    completion: EventEnvelope | None,
) -> ToolExecutionTiming:
    started = _float(execution.get("started_at")) or state.requested_at
    ended = _float(execution.get("ended_at"))
    observed_end = completion.observed_at if completion is not None else 0.0
    return ToolExecutionTiming(
        requested_at=state.requested_at,
        request_observed_at=state.requested_observed_at,
        execution_started_at=started,
        execution_ended_at=ended,
        completion_source_at=(
            _event_source_time(completion)
            if completion is not None else 0.0
        ),
        completion_observed_at=observed_end,
        pre_execution_ms=_between_ms(state.requested_at, started),
        execution_ms=_between_ms(started, ended),
        post_execution_ms=_between_ms(ended, observed_end),
        end_to_end_ms=_between_ms(state.requested_at, observed_end),
        basis=(
            "tool_execution_facts"
            if started > 0 and ended > 0
            else "request_event_only"
        ),
    )


def _tool_status(
    execution: Mapping[str, object],
    payload: Mapping[str, object],
) -> str:
    raw = str(execution.get("status") or "").strip().lower()
    if bool(payload.get("is_error")):
        if raw in {"cancelled", "canceled"}:
            return "cancelled"
        return "failed"
    if raw in {"success", "succeeded", "accepted", "partial"}:
        return raw
    return raw or "unknown"


def _command_facts(
    data: Mapping[str, object],
    payload: Mapping[str, object],
) -> CommandTerminationFacts | None:
    raw = data.get("termination")
    if not isinstance(raw, Mapping):
        if not any(
            key in data for key in ("exit_code", "timed_out", "cancelled")
        ):
            return None
        raw = {
            "exit_code": data.get("exit_code"),
            "timed_out": bool(data.get("timed_out")),
            "cancelled": bool(data.get("cancelled")),
            "termination": (
                "timeout" if bool(data.get("timed_out"))
                else "cancelled" if bool(data.get("cancelled"))
                else "exit"
            ),
        }
    values = dict(raw)
    if not values.get("output_bytes"):
        values["output_bytes"] = len(
            str(payload.get("content") or "").encode("utf-8"))
    return CommandTerminationFacts.from_mapping(values)


def _environment_stage(event: EventEnvelope) -> EnvironmentStageFact:
    payload = event.payload
    duration = payload.get("duration_ms")
    return EnvironmentStageFact(
        environment_id=str(payload.get("environment_id") or ""),
        phase=str(payload.get("phase") or payload.get("action") or ""),
        action=str(payload.get("action") or ""),
        state=str(payload.get("state") or ""),
        completed_at=_event_source_time(event),
        source_timestamp=_event_source_time(event),
        observed_at=event.observed_at,
        duration_ms=(
            _optional_float(duration)
            if duration is not None
            else None
        ),
        source_event_ids=(event.event_id,),
    )


def _side_effects_by_tool(
    records: tuple[Mapping[str, object], ...],
) -> dict[str, tuple[RuntimeSideEffectRef, ...]]:
    grouped: dict[str, list[RuntimeSideEffectRef]] = defaultdict(list)
    for record in records:
        if str(record.get("type") or "") != "runtime_side_effect":
            continue
        data = record.get("data")
        data = data if isinstance(data, Mapping) else {}
        tool_call_id = str(
            data.get("tool_call_id")
            or record.get("tool_call_id")
            or ""
        ).strip()
        if not tool_call_id:
            continue
        grouped[tool_call_id].append(RuntimeSideEffectRef(
            evidence_id=str(
                data.get("evidence_id")
                or record.get("event_id")
                or f"audit-{record.get('seq', '')}"
            ),
            backend=str(data.get("backend") or ""),
            kind=str(data.get("kind") or ""),
            occurred_at=_float(data.get("occurred_at")),
            observed_at=_float(
                data.get("observed_at") or record.get("observed_at")),
            pid=int(str(data.get("pid") or 0)),
            parent_pid=int(str(data.get("parent_pid") or 0)),
            path=str(data.get("path") or ""),
            target=str(data.get("target") or ""),
            action=str(data.get("action") or ""),
            digest=str(data.get("digest") or record.get("hash") or ""),
        ))
    return {
        key: tuple(sorted(
            values,
            key=lambda item: (
                item.occurred_at, item.observed_at, item.evidence_id),
        ))
        for key, values in grouped.items()
    }


def _infrastructure_boundaries(
    execution: Mapping[str, object],
    diagnostics: Mapping[str, object],
    environment: Mapping[str, object],
) -> tuple[InfrastructureBoundaryFact, ...]:
    boundary = infrastructure_boundary(
        execution, diagnostics, environment)
    return (boundary,) if boundary is not None else ()


def _first_failure(
    events: list[ToolDiagnosticEvent],
    final_status: str,
) -> ToolDiagnosticEvent | None:
    failures = [
        item for item in events
        if item.status.strip().lower() in _FAILURE_STATUSES
    ]
    if failures:
        return min(
            failures,
            key=lambda item: (
                item.source_timestamp, item.observed_at, item.event_id),
        )
    if final_status in _FAILURE_STATUSES:
        latest = max(
            events,
            key=lambda item: (
                item.source_timestamp, item.observed_at, item.event_id),
            default=None,
        )
        return latest
    return None


def _dominant_stage(
    timing: ToolExecutionTiming,
) -> tuple[str, float | None]:
    values = (
        ("pre_execution", timing.pre_execution_ms),
        ("execution", timing.execution_ms),
        ("post_execution", timing.post_execution_ms),
    )
    known = [
        (name, value)
        for name, value in values
        if value is not None
    ]
    if not known:
        return "", None
    return max(known, key=lambda item: item[1])


def _between_ms(start: float, end: float) -> float | None:
    if start <= 0 or end <= 0 or end < start:
        return None
    return (end - start) * 1000.0


def _float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    parsed = _float(value)
    return parsed if parsed > 0 else None


def build_loop_depth_report(
    events: Iterable[EventEnvelope],
) -> LoopDepthReport:
    """Aggregate per-run agent loop step depth and phase transitions."""
    items = list(events)
    steps_by_run: dict[str, list[int]] = defaultdict(list)
    phase_counts: dict[str, int] = defaultdict(int)
    max_steps_runs: set[str] = set()
    phase_transitions = 0
    for event in items:
        run_key = event.run_id or event.trace_id or "unknown"
        payload = event.payload
        if event.name == "step_started":
            step = _loop_int(payload.get("step"))
            steps_by_run[run_key].append(
                step if step > 0 else len(steps_by_run[run_key]) + 1)
            continue
        if event.name == "loop_phase_changed":
            phase_transitions += 1
            phase = str(
                payload.get("phase") or "unknown").strip() or "unknown"
            phase_counts[phase] += 1
            continue
        if event.name in {
            "error_classified", "task_state_changed",
            "run_finished", "run_failed",
        }:
            text = " ".join(str(payload.get(key) or "") for key in (
                "source", "category", "code", "reason", "message",
                "state", "detail",
            )).lower()
            if "max_steps" in text or "步骤上限" in text:
                max_steps_runs.add(run_key)
    depths: list[float] = []
    for values in steps_by_run.values():
        if not values:
            continue
        depth = max(values)
        if depth <= 0:
            depth = len(values)
        depths.append(float(depth))

    def percentile(fraction: float) -> float:
        value = _percentile(depths, fraction)
        return round(value, 3) if value is not None else 0.0

    runs = len(depths)
    total_steps = int(sum(depths))
    return LoopDepthReport(
        runs=runs,
        total_steps=total_steps,
        average_depth=(
            round(total_steps / runs, 3) if runs else 0.0),
        max_depth=max((int(item) for item in depths), default=0),
        p50_depth=percentile(0.50),
        p95_depth=percentile(0.95),
        p99_depth=percentile(0.99),
        phase_transitions=phase_transitions,
        max_steps_hits=len(max_steps_runs),
        phase_counts=dict(sorted(phase_counts.items())),
        metadata={
            "scope": "persisted_observability_events",
            "step_source": "step_started",
            "depth_definition": "max step number per run",
            "max_steps_signal": (
                "error_classified|task_state_changed|run_finished|run_failed"),
        },
    )


def _loop_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


__all__ = [
    "build_tool_execution_diagnosis",
    "infrastructure_boundary",
    "build_loop_depth_report",
]
