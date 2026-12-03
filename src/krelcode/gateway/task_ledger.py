"""Build layered Task ledgers without double-counting shared costs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from krelcode.contracts.attribution import AttributionStatus
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.outcome import BusinessOutcome
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.task_ledger import (
    TaskAggregationMode,
    TaskLedgerReport,
    TaskSessionTurnIndex,
)
from krelcode.contracts.task_observability import (
    TaskCostComponent,
    TaskCostEntry,
)


def build_task_ledger_report(
    *,
    business_task_id: str = "",
    runtime_execution_id: str = "",
    states: Sequence[RuntimeTaskState] = (),
    model_attempts: Sequence[GatewayAttemptMetrics] = (),
    component_entries: Sequence[TaskCostEntry] = (),
    session_index: TaskSessionTurnIndex | None = None,
    outcomes: Sequence[BusinessOutcome] = (),
    runtime_events: Sequence[Mapping[str, object]] = (),
    approval_wait_seconds: float | None = None,
    child_reports: Sequence[TaskLedgerReport] = (),
    aggregation_mode: TaskAggregationMode | str = (
        TaskAggregationMode.INCLUSIVE),
) -> TaskLedgerReport:
    """Join authoritative IDs, actual execution costs and recovery facts.

    Model cost comes from Gateway attempt records. Tool/runtime entries must
    already represent completed execution records. Child reports remain
    independently queryable; ``INCLUSIVE`` only totals each child's direct
    cost once, while ``ADDITIVE`` keeps the parent total direct-only.
    """

    normalized_business = str(business_task_id or "").strip()
    requested_runtime = str(runtime_execution_id or "").strip()
    execution_ids = {
        item.runtime_execution_id or item.task_id
        for item in states
        if (
            (not normalized_business or item.business_task_id == normalized_business)
            and (
                not requested_runtime
                or (item.runtime_execution_id or item.task_id)
                == requested_runtime
            )
        )
    }
    execution_ids.update(
        item.correlation.execution_id
        for item in model_attempts
        if item.correlation.execution_id
        and (
            not normalized_business
            or item.correlation.task_id == normalized_business
        )
    )
    if requested_runtime:
        execution_ids.add(requested_runtime)
    selected_attempts = _select_attempts(
        model_attempts, normalized_business, execution_ids)
    selected_entries = _select_entries(
        component_entries, normalized_business, execution_ids)
    task_key = normalized_business or (
        requested_runtime
        or (sorted(execution_ids)[0] if execution_ids else "")
    )
    if not task_key:
        raise ValueError("TaskLedgerReport 需要 Task 或 execution 标识")

    entries = [
        _attempt_entry(attempt)
        for attempt in selected_attempts
    ]
    entries.extend(selected_entries)
    entries = _deduplicate_entries(entries)
    component_totals = {item: 0.0 for item in TaskCostComponent}
    covered: list[TaskCostComponent] = []
    unknown: list[TaskCostComponent] = []
    unknown_sources: list[str] = []
    recovery_cost = 0.0
    for entry in entries:
        component = TaskCostComponent(entry.component)
        if entry.usage_known:
            component_totals[component] += entry.cost_usd
            if component not in covered:
                covered.append(component)
        else:
            if component not in unknown:
                unknown.append(component)
            if entry.source_id:
                unknown_sources.append(entry.source_id)
        if _is_recovery_entry(entry):
            recovery_cost += entry.cost_usd if entry.usage_known else 0.0
    selected_states = [
        state for state in states
        if (
            (not normalized_business or state.business_task_id == normalized_business)
            and (
                not execution_ids
                or (state.runtime_execution_id or state.task_id) in execution_ids
            )
        )
    ]
    recovery_count = sum(
        1 for state in selected_states
        if state.recovery_decision is not None
        or state.attempts > 1
    )
    recovery_count += sum(
        1 for event in runtime_events
        if str(event.get("event_type") or "").lower()
        in {"recovery_resumed", "recovery_resumed_after_failure"}
    )
    if session_index is not None:
        session_ids = session_index.session_ids(task_key)
        turn_count = len(session_index.turn_ids(task_key))
        index_wait = session_index.approval_wait_by_task.get(task_key, 0.0)
    else:
        session_ids = ()
        turn_count = len({
            state.turn_id for state in selected_states if state.turn_id
        })
        index_wait = 0.0
    wait_seconds = (
        index_wait
        if approval_wait_seconds is None
        else max(0.0, float(approval_wait_seconds))
    )
    selected_outcomes = [
        outcome for outcome in outcomes
        if outcome.task_id == normalized_business
        or (
            not normalized_business
            and execution_ids
            and str(outcome.metadata.get("runtime_execution_id") or "")
            in execution_ids
        )
    ]
    outcome_id = max(
        selected_outcomes,
        key=lambda item: item.recorded_at,
        default=None,
    )
    mode = TaskAggregationMode(aggregation_mode)
    direct_total = round(sum(component_totals.values()), 9)
    child_total = (
        sum(item.direct_known_cost_usd for item in child_reports)
        if mode is TaskAggregationMode.INCLUSIVE else 0.0
    )
    direct_complete = (
        not unknown
        and len(covered) == len(TaskCostComponent)
    )
    if mode is TaskAggregationMode.INCLUSIVE:
        for child in child_reports:
            for component in child.unknown_components:
                if component not in unknown:
                    unknown.append(component)
            unknown_sources.extend(child.unknown_sources)
        complete = direct_complete and all(
            child.complete for child in child_reports)
    else:
        complete = direct_complete
    return TaskLedgerReport(
        task_id=task_key,
        parent_task_id=(
            selected_states[0].parent_task_id
            if selected_states else ""
        ),
        root_task_id=(
            selected_states[0].root_task_id
            if selected_states else normalized_business or task_key
        ),
        business_task_id=normalized_business,
        runtime_execution_ids=tuple(sorted(execution_ids)),
        attribution_status=(
            AttributionStatus.ATTRIBUTED
            if normalized_business
            else AttributionStatus.UNATTRIBUTED
        ),
        session_ids=session_ids,
        turn_count=turn_count,
        attempt_count=len(selected_attempts),
        recovery_count=recovery_count,
        approval_wait_seconds=round(wait_seconds, 6),
        outcome_id=outcome_id.outcome_id if outcome_id is not None else "",
        model_cost_usd=round(
            component_totals[TaskCostComponent.MODEL], 9),
        mcp_cost_usd=round(
            component_totals[TaskCostComponent.MCP], 9),
        tool_cost_usd=round(
            component_totals[TaskCostComponent.TOOL], 9),
        environment_cost_usd=round(
            component_totals[TaskCostComponent.ENVIRONMENT], 9),
        recovery_cost_usd=round(recovery_cost, 9),
        direct_known_cost_usd=direct_total,
        total_known_cost_usd=round(direct_total + child_total, 9),
        complete=complete,
        aggregation_mode=mode,
        covered_components=tuple(covered),
        unknown_components=tuple(unknown),
        unknown_sources=tuple(dict.fromkeys(unknown_sources)),
        child_reports=tuple(child_reports),
        metadata={
            "primary_model_ledger": "gateway_attempt",
            "usage_tracker_role": "compatibility_collector",
            "tool_cost_settlement": "completed_execution_only",
            "parent_child_double_count_guard": mode.value,
            "entries": [entry.to_dict() for entry in entries],
        },
    )


def _select_attempts(
    attempts: Sequence[GatewayAttemptMetrics],
    business_task_id: str,
    execution_ids: set[str],
) -> tuple[GatewayAttemptMetrics, ...]:
    selected: list[GatewayAttemptMetrics] = []
    seen: set[str] = set()
    for attempt in attempts:
        if business_task_id:
            if attempt.correlation.task_id != business_task_id:
                continue
        elif (
            attempt.correlation.execution_id not in execution_ids
            and (
                attempt.correlation.task_id
                and attempt.correlation.task_id not in execution_ids
            )
        ):
            continue
        key = attempt.attempt_id or attempt.call_id
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        selected.append(attempt)
    return tuple(selected)


def _select_entries(
    entries: Sequence[TaskCostEntry],
    business_task_id: str,
    execution_ids: set[str],
) -> tuple[TaskCostEntry, ...]:
    return tuple(
        entry for entry in entries
        if entry.execution_completed and (
            (
                business_task_id
                and entry.business_task_id == business_task_id
            ) or (
                not business_task_id
                and entry.runtime_execution_id in execution_ids
            )
        )
    )


def _attempt_entry(attempt: GatewayAttemptMetrics) -> TaskCostEntry:
    business_task_id = attempt.correlation.task_id
    runtime_execution_id = attempt.correlation.execution_id
    return TaskCostEntry(
        task_id=business_task_id or runtime_execution_id or attempt.call_id,
        business_task_id=business_task_id,
        runtime_execution_id=runtime_execution_id,
        attribution_status=(
            "attributed" if business_task_id else "unattributed"),
        component=TaskCostComponent.MODEL,
        source_id=attempt.attempt_id or attempt.call_id,
        cost_usd=attempt.actual_cost_usd,
        usage_known=_attempt_usage_known(attempt),
        execution_completed=True,
        occurred_at=attempt.finished_at or attempt.started_at,
        metadata={
            "ledger_role": "primary_model_cost",
            "provider": attempt.provider,
            "model": attempt.model,
            "usage_source": attempt.usage_source,
            "settlement_status": attempt.settlement_status,
            "recovery_action": attempt.recovery_action,
            "recovery": bool(
                attempt.attempt_index > 0
                or attempt.recovery_action
                or attempt.error_kind
            ),
        },
    )


def _deduplicate_entries(
    entries: Sequence[TaskCostEntry],
) -> list[TaskCostEntry]:
    output: list[TaskCostEntry] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in entries:
        key = (
            entry.business_task_id or entry.runtime_execution_id,
            str(entry.component),
            entry.source_id,
        )
        if key in seen:
            continue
        seen.add(key)
        output.append(entry)
    return output


def _attempt_usage_known(attempt: GatewayAttemptMetrics) -> bool:
    source = str(attempt.usage_source or "").strip().lower()
    settlement = str(attempt.settlement_status or "").strip().lower()
    return bool(
        source
        and source not in {"unknown", "unavailable", "missing"}
        and settlement
        and settlement not in {"unknown", "unknown_hold"}
        and not attempt.unknown_hold
    )


def _is_recovery_entry(entry: TaskCostEntry) -> bool:
    metadata: Mapping[str, Any] = entry.metadata
    return bool(
        metadata.get("phase") == "recovery"
        or metadata.get("recovery") is True
        or metadata.get("recovery_action")
    )


__all__ = ["build_task_ledger_report"]
