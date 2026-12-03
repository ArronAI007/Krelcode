"""Read-only joins across Krelcode's independent cost ledgers."""

from __future__ import annotations

from krelcode.contracts.cost_governance import (
    CostCategory,
    CostDimensions,
    CostLedgerEntry,
)
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayCorrelation
from krelcode.contracts.task_ledger import TaskLedgerReport
from krelcode.contracts.task_observability import (
    TaskCostComponent,
    TaskCostEntry,
    TaskCostSummaryComponent,
    TaskCostSummaryEntry,
)
from krelcode.gateway.task_cost import (
    TaskCostSummaryProjector,
    build_task_cost_summary,
)


def _attempt() -> GatewayAttemptMetrics:
    return GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id="request-1",
            call_id="call-1",
            task_id="business-1",
            execution_id="execution-1",
            tenant_id="tenant-1",
        ),
        request_reservation_id="reservation-1",
        attempt_id="attempt-1",
        attempt_index=0,
        requested_model="coding",
        provider="provider-a",
        model="model-a",
        adapter_version="adapter-v1",
        usage_source="provider",
        settlement_status="settled",
        outcome="completed",
        actual_cost_usd=0.25,
        started_at=1.0,
        finished_at=2.0,
    )


def test_task_cost_summary_joins_ledgers_without_double_counting() -> None:
    dimensions = CostDimensions(
        tenant_id="tenant-1",
        project_id="project-1",
        business_task_id="business-1",
        runtime_execution_id="execution-1",
    )
    summary = build_task_cost_summary(
        "business-1",
        model_attempts=(_attempt(),),
        component_entries=(
            TaskCostEntry(
                task_id="business-1",
                component=TaskCostComponent.MCP,
                source_id="mcp-call",
                business_task_id="business-1",
                cost_usd=0.30,
            ),
            TaskCostEntry(
                task_id="business-1",
                component=TaskCostComponent.TOOL,
                source_id="tool-call",
                business_task_id="business-1",
                cost_usd=0.40,
            ),
            TaskCostEntry(
                task_id="business-1",
                component=TaskCostComponent.ENVIRONMENT,
                source_id="environment",
                business_task_id="business-1",
                cost_usd=0.50,
            ),
        ),
        governance_entries=(
            CostLedgerEntry(
                category=CostCategory.MODEL,
                dimensions=dimensions,
                amount_usd=0.25,
                attempt_id="attempt-1",
                source_system="gateway",
            ),
            CostLedgerEntry(
                category=CostCategory.STORAGE,
                dimensions=dimensions,
                amount_usd=0.10,
                object_id="artifact-1",
                source_system="storage",
            ),
            CostLedgerEntry(
                category=CostCategory.INDEX,
                dimensions=dimensions,
                amount_usd=0.05,
                object_id="index-1",
                source_system="index",
            ),
        ),
        supplemental_entries=(
            TaskCostSummaryEntry(
                business_task_id="business-1",
                component=TaskCostSummaryComponent.NETWORK,
                source_id="egress-1",
                source_ledger="egress_audit",
                cost_usd=0.02,
            ),
            TaskCostSummaryEntry(
                business_task_id="business-1",
                component=TaskCostSummaryComponent.HUMAN_REVIEW,
                source_id="approval-1",
                source_ledger="approval_ledger",
                cost_usd=0.15,
            ),
            TaskCostSummaryEntry(
                business_task_id="business-1",
                component=TaskCostSummaryComponent.COMPENSATION,
                source_id="compensation-1",
                source_ledger="side_effect_ledger",
                cost_usd=0.03,
            ),
        ),
        task_ledger=TaskLedgerReport(
            task_id="business-1",
            business_task_id="business-1",
            runtime_execution_ids=("execution-1",),
            recovery_cost_usd=0.10,
            approval_wait_seconds=30.0,
        ),
    )

    assert summary.model_cost_usd == 0.25
    assert summary.mcp_cost_usd == 0.30
    assert summary.tool_cost_usd == 0.40
    assert summary.environment_cost_usd == 0.50
    assert summary.storage_cost_usd == 0.10
    assert summary.index_cost_usd == 0.05
    assert summary.network_cost_usd == 0.02
    assert summary.human_review_cost_usd == 0.15
    assert summary.compensation_cost_usd == 0.03
    assert summary.retry_cost_usd == 0.10
    assert summary.approval_wait_seconds == 30.0
    assert summary.total_known_cost_usd == 1.8
    assert summary.complete is True
    assert summary.metadata["retry_cost_in_total"] is False
    assert len([
        item for item in summary.entries
        if item.component is TaskCostSummaryComponent.MODEL
    ]) == 1


def test_task_cost_summary_keeps_missing_usage_unknown() -> None:
    summary = build_task_cost_summary(
        "business-1",
        model_attempts=(_attempt(),),
        supplemental_entries=(
            TaskCostSummaryEntry(
                business_task_id="business-1",
                component=TaskCostSummaryComponent.NETWORK,
                source_id="egress-unknown",
                source_ledger="egress_audit",
                usage_known=False,
            ),
        ),
    )
    assert summary.complete is False
    assert TaskCostSummaryComponent.STORAGE in summary.unknown_components
    assert TaskCostSummaryComponent.NETWORK in summary.unknown_components
    assert TaskCostSummaryComponent.RETRY in summary.unknown_components
    assert "egress-unknown" in summary.unknown_sources


def test_task_cost_summary_projector_is_read_only_adapter() -> None:
    projector = TaskCostSummaryProjector(
        model_attempts=lambda: (_attempt(),),
        task_ledger=lambda task_id: TaskLedgerReport(
            task_id=task_id,
            business_task_id=task_id,
            recovery_cost_usd=0.02,
        ),
    )
    summary = projector.summarize("business-1")
    assert summary.model_cost_usd == 0.25
    assert summary.retry_cost_usd == 0.02
    assert summary.metadata["read_only_projection"] is True
