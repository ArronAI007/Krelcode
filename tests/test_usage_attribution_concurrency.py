"""Stable usage attribution and separated concurrency observations."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.scheduling.bootstrap.composition.gateways import configured_agent_gateway_quota
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.attribution import UsageAttribution, stable_project_id
from krelcode.contracts.budget import (
    BudgetAction,
    BudgetDimension,
    BudgetDimensionState,
    BudgetLevel,
    BudgetSnapshot,
)
from krelcode.contracts.cost_governance import CostDimensions
from krelcode.contracts.gateway_decision import GatewayLayer, TenantQuota
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota
from krelcode.scheduling.runtime.execution.fair_scheduler import LocalFairTaskScheduler
from krelcode.scheduling.runtime.execution.task_state_store import state_from_mapping, state_to_mapping, task_from_mapping, task_to_mapping


def test_usage_attribution_keeps_auth_and_finance_dimensions_separate(
    tmp_path: Path,
) -> None:
    attribution = UsageAttribution(
        principal_id="alice",
        tenant_id="tenant-a",
        organization_id="org-a",
        project_id="project-stable",
        workspace_id="workspace-a",
        agent_id="agent-a",
        workload_id="workload-ci",
        task_id="task-a",
        task_type="coding",
    )
    dimensions = CostDimensions.from_attribution(attribution)
    context = GatewayContext(
        request_id="request-a",
        tenant_id="tenant-a",
        principal_id="alice",
        project_id="project-stable",
        workspace_id="workspace-a",
        agent_id="agent-a",
        attribution=UsageAttribution(
            workload_id="workload-ci",
            project_id="project-stable",
        ),
    )

    correlation = context.correlation(task_id="task-a")
    assert dimensions.principal_id == "alice"
    assert dimensions.workload_id == "workload-ci"
    assert dimensions.project_id == "project-stable"
    assert correlation.principal_id == "alice"
    assert correlation.workload_id == "workload-ci"
    assert correlation.project_id == "project-stable"

    local_id = stable_project_id(tmp_path)
    assert local_id.startswith("project-")
    assert str(tmp_path) not in local_id
    assert stable_project_id(tmp_path) == local_id
    assert stable_project_id(tmp_path, "project-explicit") == (
        "project-explicit")
    hashed_path_id = stable_project_id(tmp_path, str(tmp_path))
    assert str(tmp_path) not in hashed_path_id
    assert hashed_path_id.startswith("project-")


def test_gateway_inflight_and_budget_pressure_are_explicit() -> None:
    quota = InMemoryTenantQuota(TenantQuota(
        max_concurrent=2,
        max_requests_per_minute=10,
        max_tokens_per_minute=100,
        max_cost_usd_per_task=1.0,
    ))
    attribution = UsageAttribution(
        tenant_id="tenant-a",
        principal_id="alice",
        project_id="project-a",
        workspace_id="workspace-a",
        agent_id="agent-a",
        workload_id="workload-a",
        task_id="task-a",
    )

    decision = quota.reserve(
        "tenant-a",
        tokens=25,
        cost_usd=0.1,
        layer=GatewayLayer.AGENT,
        task_id="task-a",
        attribution=attribution,
    )

    pressure = decision.metadata["budget_pressure"]
    assert decision.allowed
    assert decision.metadata["usage_attribution"]["project_id"] == (
        "project-a")
    assert quota.concurrency_snapshot().gateway_inflight_requests == 1
    assert {item["dimension"] for item in pressure} == {
        "request_window",
        "token_window",
        "task_cost",
    }
    assert all(
        0.0 <= item["remaining_ratio"] <= 1.0
        for item in pressure
    )
    assert next(
        item for item in pressure
        if item["dimension"] == "token_window"
    )["estimated_exhaustion_seconds"] is not None

    reservation_id = str(decision.metadata["reservation_id"])
    quota.settle(reservation_id, tokens=25, cost_usd=0.1)
    assert quota.concurrency_snapshot().gateway_inflight_requests == 0


def test_enterprise_agent_gateway_quota_is_optional_locally() -> None:
    assert configured_agent_gateway_quota(enterprise_enabled=False) is None
    assert isinstance(
        configured_agent_gateway_quota(enterprise_enabled=True),
        InMemoryTenantQuota,
    )


def test_fairness_metrics_cover_project_agent_and_task_type() -> None:
    async def scenario() -> None:
        scheduler = LocalFairTaskScheduler(
            max_active=1,
            max_active_per_tenant=2,
            background_reserved_slots=0,
        )
        first = UsageAttribution(
            tenant_id="tenant-a",
            project_id="project-a",
            agent_id="agent-a",
            task_type="coding",
        )
        second = UsageAttribution(
            tenant_id="tenant-a",
            project_id="project-b",
            agent_id="agent-b",
            task_type="review",
        )
        await scheduler.acquire(
            "task-a",
            tenant_id="tenant-a",
            scheduling_class="interactive",
            attribution=first,
        )
        waiter = asyncio.create_task(scheduler.acquire(
            "task-b",
            tenant_id="tenant-a",
            scheduling_class="normal",
            attribution=second,
        ))
        await asyncio.sleep(0.02)
        queued = scheduler.fairness_snapshot()
        assert next(
            item for item in queued
            if item.project_id == "project-b"
        ).queued_tasks == 1

        await scheduler.release(
            "task-a",
            tenant_id="tenant-a",
            scheduling_class="interactive",
            attribution=first,
        )
        await waiter
        await scheduler.release(
            "task-b",
            tenant_id="tenant-a",
            scheduling_class="normal",
            attribution=second,
        )
        metrics = scheduler.fairness_snapshot()
        sample = next(
            item for item in metrics if item.project_id == "project-b")
        assert sample.agent_id == "agent-b"
        assert sample.task_type == "review"
        assert sample.wait_samples == 1
        assert sample.queue_wait_p95_ms > 0
        assert sample.queue_wait_p99_ms > 0

    asyncio.run(scenario())


def test_usage_attribution_survives_runtime_state_round_trip() -> None:
    request = ApplicationRequestFactory.from_input_source(
        "sdk", goal="implement")
    attribution = UsageAttribution(
        principal_id="alice",
        tenant_id="tenant-a",
        organization_id="org-a",
        project_id="project-a",
        workspace_id="workspace-a",
        agent_id="agent-a",
        workload_id="workload-a",
        task_id="task-a",
        task_type="coding",
    )
    task = RuntimeTask(
        turn_id="turn-a",
        message="implement",
        application=request,
        identity=RuntimeIdentity(
            principal_id="alice",
            tenant_id="tenant-a",
            organization_id="org-a",
        ),
        attribution=attribution,
    )
    state = RuntimeTaskState(
        task_id="task-a",
        turn_id="turn-a",
        status=RuntimeTaskStatus.QUEUED,
        attribution=attribution,
    )

    restored_task = task_from_mapping(task_to_mapping(task))
    restored_state = state_from_mapping(state_to_mapping(state))

    assert restored_task.attribution == attribution
    assert restored_state.attribution.business_task_id == "task-a"
    assert restored_state.attribution.runtime_execution_id == "task-a"
    assert restored_state.attribution_status.value == "attributed"


def test_harness_budget_snapshot_emits_unified_pressure_shape() -> None:
    snapshot = BudgetSnapshot(
        action=BudgetAction.CONVERGE,
        dimensions=(
            BudgetDimensionState(
                BudgetDimension.TOOL_CALLS,
                used=8,
                soft_limit=8,
                hard_limit=10,
                level=BudgetLevel.SOFT_LIMIT,
                remaining=2,
            ),
        ),
        soft_dimensions=("tool_calls",),
    )
    pressure = snapshot.pressure_signals(
        attribution=UsageAttribution(
            principal_id="alice",
            tenant_id="tenant-a",
            project_id="project-a",
            workspace_id="workspace-a",
            agent_id="agent-a",
            workload_id="workload-a",
            task_id="task-a",
        )
    )

    assert len(pressure) == 1
    assert pressure[0].dimension == "tool_calls"
    assert pressure[0].remaining_ratio == 0.2
    assert pressure[0].attribution.principal_id == "alice"
