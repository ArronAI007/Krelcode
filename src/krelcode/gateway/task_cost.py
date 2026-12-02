"""Read-only Task cost projection across Gateway and execution components."""

from __future__ import annotations

from collections.abc import Sequence

from krelcode.contracts.gateway import GatewayAttemptMetrics
from krelcode.contracts.task_observability import (
    TaskCostComponent,
    TaskCostEntry,
    TaskCostReport,
)


def build_task_cost_report(
    task_id: str,
    *,
    model_attempts: Sequence[GatewayAttemptMetrics] = (),
    component_entries: Sequence[TaskCostEntry] = (),
) -> TaskCostReport:
    """Aggregate known costs for one authoritative Task ID."""
    normalized_task_id = str(task_id or "").strip()
    entries: list[TaskCostEntry] = []
    untasked_attempts = 0
    ignored_attempts = 0
    seen_attempts: set[str] = set()
    for attempt in model_attempts:
        attempt_task = str(attempt.correlation.task_id or "").strip()
        if not attempt_task:
            untasked_attempts += 1
            continue
        if attempt_task != normalized_task_id:
            ignored_attempts += 1
            continue
        attempt_key = attempt.attempt_id or attempt.call_id
        if attempt_key and attempt_key in seen_attempts:
            continue
        if attempt_key:
            seen_attempts.add(attempt_key)
        entries.append(TaskCostEntry(
            task_id=attempt_task,
            component=TaskCostComponent.MODEL,
            source_id=attempt.attempt_id or attempt.call_id,
            business_task_id=attempt_task,
            runtime_execution_id=attempt.correlation.execution_id,
            attribution_status="attributed",
            cost_usd=attempt.actual_cost_usd,
            usage_known=_model_usage_known(attempt),
            occurred_at=attempt.finished_at or attempt.started_at,
            metadata={
                "provider": attempt.provider,
                "model": attempt.model,
                "usage_source": attempt.usage_source,
                "settlement_status": attempt.settlement_status,
            },
        ))
    ignored_components = 0
    seen_components: set[tuple[str, str, str, str]] = set()
    for entry in component_entries:
        if entry.task_id != normalized_task_id:
            ignored_components += 1
            continue
        entry_key = (
            str(entry.component),
            entry.source_id,
            entry.business_task_id,
            entry.runtime_execution_id,
        )
        if entry_key in seen_components:
            continue
        seen_components.add(entry_key)
        entries.append(entry)

    by_component: dict[TaskCostComponent, list[TaskCostEntry]] = {
        item: [] for item in TaskCostComponent
    }
    for entry in entries:
        by_component[TaskCostComponent(entry.component)].append(entry)
    covered: list[TaskCostComponent] = []
    unknown: list[TaskCostComponent] = []
    unknown_sources: list[str] = []
    component_costs: dict[TaskCostComponent, float] = {}
    for component, items in by_component.items():
        known = [item for item in items if item.usage_known]
        missing = [item for item in items if not item.usage_known]
        if known:
            covered.append(component)
        if not known or missing:
            unknown.append(component)
        unknown_sources.extend(
            item.source_id for item in missing if item.source_id)
        component_costs[component] = round(sum(
            item.cost_usd for item in known), 9)
    total = round(sum(component_costs.values()), 9)
    complete = not unknown and len(covered) == len(TaskCostComponent)
    return TaskCostReport(
        task_id=normalized_task_id,
        model_cost_usd=component_costs[TaskCostComponent.MODEL],
        mcp_cost_usd=component_costs[TaskCostComponent.MCP],
        tool_cost_usd=component_costs[TaskCostComponent.TOOL],
        environment_cost_usd=(
            component_costs[TaskCostComponent.ENVIRONMENT]),
        total_known_cost_usd=total,
        complete=complete,
        covered_components=tuple(covered),
        unknown_components=tuple(unknown),
        unknown_sources=tuple(unknown_sources),
        entries=tuple(sorted(
            entries,
            key=lambda item: (
                TaskCostComponent(item.component).value,
                item.occurred_at,
                item.source_id,
            ),
        )),
        metadata={
            "join_key": "task_id",
            "trace_fallback_used": False,
            "untasked_model_attempts": untasked_attempts,
            "ignored_model_attempts": ignored_attempts,
            "ignored_component_entries": ignored_components,
            "known_cost_is_total_task_cost": complete,
            "primary_model_ledger": "gateway_attempt",
            "attempt_deduplication": "attempt_id_or_call_id",
            "cost_scope": [
                "model",
                "mcp",
                "tool",
                "environment",
            ],
        },
    )


def _model_usage_known(attempt: GatewayAttemptMetrics) -> bool:
    source = str(attempt.usage_source or "").strip().lower()
    settlement = str(attempt.settlement_status or "").strip().lower()
    return bool(
        source
        and source not in {"unknown", "unavailable"}
        and settlement
        and settlement not in {"unknown", "unknown_hold"}
        and not attempt.unknown_hold
    )


__all__ = ["build_task_cost_report"]
