"""Read-only Task cost projection across Gateway and execution components."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.cost_governance import (
    CostCategory,
    CostLedgerEntry,
)
from krelcode.contracts.task_observability import (
    TaskCostComponent,
    TaskCostEntry,
    TaskCostReport,
    TaskCostSummary,
    TaskCostSummaryComponent,
    TaskCostSummaryEntry,
    TaskCostSummaryPort,
)
from krelcode.contracts.task_ledger import TaskLedgerReport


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
                "attempt_id": attempt.attempt_id,
                "call_id": attempt.call_id,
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


def build_task_cost_summary(
    task_id: str,
    *,
    model_attempts: Sequence[GatewayAttemptMetrics] = (),
    component_entries: Sequence[TaskCostEntry] = (),
    governance_entries: Sequence[CostLedgerEntry] = (),
    supplemental_entries: Sequence[TaskCostSummaryEntry] = (),
    task_ledger: TaskLedgerReport | None = None,
) -> TaskCostSummary:
    """Join existing ledgers into one non-authoritative read model."""

    normalized = str(task_id or "").strip()
    if not normalized:
        raise ValueError("TaskCostSummary.business_task_id 不能为空")
    base = build_task_cost_report(
        normalized,
        model_attempts=model_attempts,
        component_entries=component_entries,
    )
    entries = [
        TaskCostSummaryEntry(
            business_task_id=normalized,
            runtime_execution_id=entry.runtime_execution_id,
            component=TaskCostSummaryComponent(entry.component),
            source_id=entry.source_id,
            source_ledger=(
                "gateway_attempt"
                if entry.component is TaskCostComponent.MODEL
                else "task_cost_ledger"),
            attempt_id=str(entry.metadata.get("attempt_id") or ""),
            cost_usd=entry.cost_usd,
            usage_known=entry.usage_known,
            occurred_at=entry.occurred_at,
            metadata=entry.metadata,
        )
        for entry in base.entries
    ]
    for entry in governance_entries:
        entry_task = (
            entry.dimensions.business_task_id
            or entry.dimensions.task_id
        )
        if entry_task != normalized:
            continue
        component = _summary_component(entry.category)
        known = bool(entry.metadata.get("usage_known", True))
        entries.append(TaskCostSummaryEntry(
            business_task_id=normalized,
            runtime_execution_id=entry.dimensions.runtime_execution_id,
            component=component,
            source_id=entry.attempt_id or entry.call_id or entry.entry_id,
            source_ledger="governance_cost_ledger",
            attempt_id=entry.attempt_id,
            cost_usd=entry.amount_usd,
            usage_known=known,
            occurred_at=entry.at,
            metadata={
                **dict(entry.metadata),
                "object_id": entry.object_id,
                "category": CostCategory(entry.category).value,
            },
        ))
    entries.extend(
        item for item in supplemental_entries
        if item.business_task_id == normalized
    )
    if task_ledger is not None:
        entries.append(TaskCostSummaryEntry(
            business_task_id=normalized,
            runtime_execution_id=(
                task_ledger.runtime_execution_ids[0]
                if task_ledger.runtime_execution_ids else ""),
            component=TaskCostSummaryComponent.RETRY,
            source_id="task-ledger:recovery",
            source_ledger="task_ledger",
            cost_usd=task_ledger.recovery_cost_usd,
            usage_known=True,
            occurred_at=time.time(),
            metadata={"overlay": True, "in_total": False},
        ))
    entries = _deduplicate_summary_entries(entries)
    by_component = {
        component: [
            item for item in entries if item.component is component
        ]
        for component in TaskCostSummaryComponent
    }
    component_costs: dict[TaskCostSummaryComponent, float] = {}
    covered: list[TaskCostSummaryComponent] = []
    unknown: list[TaskCostSummaryComponent] = []
    unknown_sources: list[str] = []
    for component, items in by_component.items():
        known_items = [item for item in items if item.usage_known]
        if known_items:
            covered.append(component)
        if not known_items or any(not item.usage_known for item in items):
            unknown.append(component)
        unknown_sources.extend(
            item.source_id for item in items if not item.usage_known)
        component_costs[component] = round(sum(
            item.cost_usd for item in known_items), 9)
    additive = tuple(
        component for component in TaskCostSummaryComponent
        if component is not TaskCostSummaryComponent.RETRY
    )
    total = round(sum(component_costs[item] for item in additive), 9)
    runtime_execution_ids = tuple(dict.fromkeys(
        item.runtime_execution_id for item in entries
        if item.runtime_execution_id
    ))
    retry_cost = component_costs[TaskCostSummaryComponent.RETRY]
    approval_wait = (
        task_ledger.approval_wait_seconds
        if task_ledger is not None else 0.0)
    return TaskCostSummary(
        business_task_id=normalized,
        runtime_execution_ids=runtime_execution_ids,
        model_cost_usd=component_costs[
            TaskCostSummaryComponent.MODEL],
        mcp_cost_usd=component_costs[
            TaskCostSummaryComponent.MCP],
        tool_cost_usd=component_costs[
            TaskCostSummaryComponent.TOOL],
        environment_cost_usd=component_costs[
            TaskCostSummaryComponent.ENVIRONMENT],
        storage_cost_usd=component_costs[
            TaskCostSummaryComponent.STORAGE],
        index_cost_usd=component_costs[
            TaskCostSummaryComponent.INDEX],
        network_cost_usd=component_costs[
            TaskCostSummaryComponent.NETWORK],
        human_review_cost_usd=component_costs[
            TaskCostSummaryComponent.HUMAN_REVIEW],
        compensation_cost_usd=component_costs[
            TaskCostSummaryComponent.COMPENSATION],
        retry_cost_usd=retry_cost,
        approval_wait_seconds=approval_wait,
        total_known_cost_usd=total,
        complete=not unknown,
        covered_components=tuple(covered),
        unknown_components=tuple(unknown),
        unknown_sources=tuple(unknown_sources),
        entries=tuple(sorted(
            entries,
            key=lambda item: (
                TaskCostSummaryComponent(item.component).value,
                item.occurred_at,
                item.source_id,
            ),
        )),
        metadata={
            "read_only_projection": True,
            "physical_ledgers": [
                "gateway_attempts",
                "task_cost_ledger",
                "governance_cost_ledger",
                "task_ledger",
            ],
            "retry_cost_is_overlay": True,
            "retry_cost_in_total": False,
            "approval_wait_is_duration_not_cost": True,
            "join_key": "business_task_id",
        },
    )


class TaskCostSummaryProjector(TaskCostSummaryPort):
    """Read-only adapter over independently authoritative cost sources."""

    def __init__(
        self,
        *,
        model_attempts: Callable[
            [], Sequence[GatewayAttemptMetrics]] = lambda: (),
        component_entries: Callable[[], Sequence[TaskCostEntry]] = lambda: (),
        governance_entries: Callable[
            [], Sequence[CostLedgerEntry]] = lambda: (),
        supplemental_entries: Callable[
            [], Sequence[TaskCostSummaryEntry]] = lambda: (),
        task_ledger: Callable[
            [str], TaskLedgerReport | None] | None = None,
    ) -> None:
        self.model_attempts = model_attempts
        self.component_entries = component_entries
        self.governance_entries = governance_entries
        self.supplemental_entries = supplemental_entries
        self.task_ledger = task_ledger

    def summarize(self, business_task_id: str) -> TaskCostSummary:
        task_id = str(business_task_id or "").strip()
        return build_task_cost_summary(
            task_id,
            model_attempts=self.model_attempts(),
            component_entries=self.component_entries(),
            governance_entries=self.governance_entries(),
            supplemental_entries=self.supplemental_entries(),
            task_ledger=(
                self.task_ledger(task_id)
                if self.task_ledger is not None else None
            ),
        )


def _summary_component(
    category: CostCategory | str,
) -> TaskCostSummaryComponent:
    return {
        CostCategory.MODEL: TaskCostSummaryComponent.MODEL,
        CostCategory.STORAGE: TaskCostSummaryComponent.STORAGE,
        CostCategory.INDEX: TaskCostSummaryComponent.INDEX,
    }[CostCategory(category)]


def _deduplicate_summary_entries(
    entries: Sequence[TaskCostSummaryEntry],
) -> list[TaskCostSummaryEntry]:
    output: list[TaskCostSummaryEntry] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in entries:
        key = (
            TaskCostSummaryComponent(entry.component).value,
            entry.attempt_id or entry.source_id,
            entry.runtime_execution_id,
        )
        if key in seen:
            continue
        seen.add(key)
        output.append(entry)
    return output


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


__all__ = [
    "TaskCostSummaryProjector",
    "build_task_cost_report",
    "build_task_cost_summary",
]
