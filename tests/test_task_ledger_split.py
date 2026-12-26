"""Task identity, idempotent cost ledger and layered Task reports."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.usage import UsageTracker
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.query import QueryEngine
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.attribution import AttributionStatus, UsageAttribution
from krelcode.contracts.cost_governance import CostDimensions
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayCorrelation
from krelcode.contracts.outcome import BusinessOutcome, OutcomeSource, OutcomeStatus
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_ledger import (
    TaskAggregationMode,
    TaskTurnLink,
    TaskUsageAllocationMode,
)
from krelcode.contracts.task_observability import TaskCostComponent, TaskCostEntry
from krelcode.contracts.tool import ToolExecutionRuntime
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.core.events import LLMResponseReceived
from krelcode.core.messages import Message
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.task_ledger import build_task_ledger_report
from krelcode.observability.cost_governance import LocalCostLedger
from krelcode.observability.task_cost_ledger import LocalTaskCostLedger
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.state.session.task_index import build_task_session_turn_index
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


class _Executor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return "ok"


def _task(
    *,
    task_id: str = "",
    business_task_id: str = "",
    runtime_execution_id: str = "",
) -> RuntimeTask:
    attribution = (
        UsageAttribution(
            principal_id="alice",
            tenant_id="tenant-a",
            project_id="project-a",
            business_task_id=business_task_id,
        )
        if business_task_id
        else UsageAttribution(
            principal_id="alice",
            tenant_id="tenant-a",
            project_id="project-a",
        )
    )
    return RuntimeTask(
        turn_id="turn-1",
        message="implement",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="implement"),
        identity=RuntimeIdentity(
            principal_id="alice",
            tenant_id="tenant-a",
        ),
        attribution=attribution,
        task_id=task_id,
        business_task_id=business_task_id,
        runtime_execution_id=runtime_execution_id,
    )


def test_missing_business_task_only_creates_runtime_execution(
) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime()
        handle = runtime.submit(_task(), _Executor())
        state = runtime.inspect(handle.task_id)
        assert state.business_task_id == ""
        assert state.runtime_execution_id == handle.task_id
        assert state.attribution_status is AttributionStatus.UNATTRIBUTED
        assert state.attribution.business_task_id == ""
        assert state.attribution.runtime_execution_id == handle.task_id
        assert await handle.wait() == "ok"

    asyncio.run(scenario())


def test_explicit_business_task_and_runtime_execution_are_distinct() -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime()
        handle = runtime.submit(_task(
            task_id="execution-supplied",
            business_task_id="business-1",
            runtime_execution_id="execution-supplied",
        ), _Executor())
        state = runtime.inspect(handle.task_id)
        assert handle.task_id == "execution-supplied"
        assert state.business_task_id == "business-1"
        assert state.runtime_execution_id == "execution-supplied"
        assert state.attribution_status is AttributionStatus.ATTRIBUTED
        assert await handle.wait() == "ok"

    asyncio.run(scenario())


def test_query_accepts_explicit_runtime_execution_id(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=["done"]),
            registry=ToolRegistry([]),
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        runtime = LocalTaskRuntime()
        engine = QueryEngine(loop, task_runtime=runtime)
        query = engine.start(
            "work",
            task_id="business-query",
            runtime_execution_id="execution-query",
        )
        assert await query.wait() == "done"
        assert query.task_id == "execution-query"
        assert query.business_task_id == "business-query"
        assert query.runtime_execution_id == "execution-query"
        assert runtime.inspect("execution-query").attribution_status.value == (
            "attributed")

    asyncio.run(scenario())


def test_model_cost_append_is_idempotent_by_attempt(
    tmp_path: Path,
) -> None:
    ledger = LocalCostLedger(tmp_path / "cost.jsonl")
    first = ledger.record_model_usage(
        tokens=10,
        amount_usd=0.2,
        dimensions=CostDimensions(
            task_id="business-1",
            business_task_id="business-1",
        ),
        entry_id="model-attempt-attempt-1",
        attempt_id="attempt-1",
    )
    second = ledger.record_model_usage(
        tokens=10,
        amount_usd=0.2,
        dimensions=first.dimensions,
        entry_id="model-attempt-attempt-1",
        attempt_id="attempt-1",
    )
    assert first == second
    assert len(ledger.entries()) == 1

    tracker = UsageTracker(model="gpt-4.1")
    tracker.attach_cost_ledger(
        ledger,
        lambda: first.dimensions,
    )
    event = LLMResponseReceived(
        Message("assistant", "done"),
        {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10},
        call_id="call-1",
        attempt_id="attempt-usage",
        business_task_id="business-1",
        runtime_execution_id="execution-1",
        step=1,
    )
    tracker.on_event(event)
    tracker.on_event(event)
    usage_entries = [
        item for item in ledger.entries()
        if item.attempt_id == "attempt-usage"
    ]
    assert len(usage_entries) == 1


def test_gateway_attempt_is_primary_and_deduplicated(
    tmp_path: Path,
) -> None:
    ledger = LocalCostLedger(tmp_path / "cost.jsonl")
    metrics = InMemoryGatewayMetrics(cost_ledger=ledger)
    attempt = GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id="request-1",
            call_id="call-1",
            task_id="business-1",
            execution_id="execution-1",
            tenant_id="tenant-a",
        ),
        request_reservation_id="reservation-1",
        attempt_id="attempt-1",
        attempt_index=0,
        requested_model="coding",
        provider="provider-a",
        model="model-a",
        adapter_version="v1",
        usage_source="provider",
        settlement_status="settled",
        outcome="completed",
        started_at=1.0,
        finished_at=2.0,
        actual_cost_usd=0.25,
    )
    metrics.record_attempt(attempt)
    metrics.record_attempt(attempt)
    assert len(metrics.attempts) == 1
    entries = ledger.entries()
    assert len(entries) == 1
    assert entries[0].entry_id == "model-attempt-attempt-1"
    assert entries[0].metadata["ledger_role"] == "primary_model_cost"
    tracker = UsageTracker(model="gpt-4.1")
    tracker.attach_cost_ledger(
        ledger,
        lambda: CostDimensions(
            task_id="business-1",
            business_task_id="business-1",
            runtime_execution_id="execution-1",
        ),
    )
    tracker.on_event(LLMResponseReceived(
        Message("assistant", "done"),
        {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10},
        call_id="call-1",
        attempt_id="attempt-1",
        business_task_id="business-1",
        runtime_execution_id="execution-1",
        step=1,
    ))
    assert len(ledger.entries()) == 1


def test_task_session_index_supports_turn_and_explicit_sharing() -> None:
    records = (
        {
            "type": "user_input",
            "ts": 1.0,
            "business_task_id": "business-1",
            "runtime_execution_id": "execution-1",
            "session_id": "session-1",
            "turn_id": "turn-1",
            "call_id": "call-shared",
        },
        {
            "type": "user_input",
            "ts": 2.0,
            "business_task_id": "business-2",
            "runtime_execution_id": "execution-2",
            "session_id": "session-1",
            "turn_id": "turn-2",
            "call_id": "call-shared",
        },
        {
            "type": "approval_requested",
            "ts": 3.0,
            "request_id": "approval-1",
            "business_task_id": "business-1",
            "session_id": "session-1",
            "turn_id": "turn-1",
        },
        {
            "type": "approval_resolved",
            "ts": 8.0,
            "request_id": "approval-1",
            "business_task_id": "business-1",
            "session_id": "session-1",
            "turn_id": "turn-1",
        },
    )
    index = build_task_session_turn_index(
        records,
        links=(
            TaskTurnLink(
                business_task_id="business-1",
                runtime_execution_id="execution-1",
                session_id="session-1",
                turn_id="turn-1",
                call_ids=("call-shared",),
                allocation_mode=TaskUsageAllocationMode.BY_TURN,
            ),
            TaskTurnLink(
                business_task_id="business-2",
                runtime_execution_id="execution-2",
                session_id="session-1",
                turn_id="turn-2",
                call_ids=("call-shared",),
                allocation_mode=TaskUsageAllocationMode.BY_TURN,
            ),
        ),
    )
    allocation = index.allocate_call("call-shared")
    assert [item[1] for item in allocation] == [0.5, 0.5]
    assert index.session_ids("business-1") == ("session-1",)
    assert index.approval_wait_by_task["business-1"] == 5.0


def test_task_ledger_reports_sessions_recovery_and_actual_tool_cost(
    tmp_path: Path,
) -> None:
    tool_ledger = LocalTaskCostLedger(tmp_path / "task-costs.jsonl")
    settled = tool_ledger.record_tool_execution(
        business_task_id="business-1",
        runtime_execution_id="execution-1",
        tool_call_id="tool-call-1",
        tool_name="run",
        result=ToolExecutionResult(
            content="ok",
            runtime=ToolExecutionRuntime.MCP,
            ended_at=10.0,
            cost={"amount_usd": 0.3, "usage_known": True},
        ),
    )
    state = RuntimeTaskState(
        task_id="execution-1",
        turn_id="turn-1",
        status=RuntimeTaskStatus.COMPLETED,
        business_task_id="business-1",
        runtime_execution_id="execution-1",
        attribution_status="attributed",
        attempts=2,
    )
    attempt = GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id="request-1",
            task_id="business-1",
            execution_id="execution-1",
            session_id="session-1",
            turn_id="turn-1",
        ),
        request_reservation_id="request-reservation",
        attempt_id="attempt-1",
        attempt_index=1,
        requested_model="coding",
        provider="provider-a",
        model="model-a",
        adapter_version="v1",
        usage_source="provider",
        settlement_status="settled",
        outcome="completed",
        started_at=1.0,
        finished_at=2.0,
        actual_cost_usd=0.5,
        recovery_action="fallback_selected",
    )
    index = build_task_session_turn_index(({
        "type": "user_input",
        "business_task_id": "business-1",
        "runtime_execution_id": "execution-1",
        "session_id": "session-1",
        "turn_id": "turn-1",
    },))
    outcome = BusinessOutcome(
        trace_id="trace-1",
        task_id="business-1",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.CI,
        outcome_id="outcome-1",
    )
    report = build_task_ledger_report(
        business_task_id="business-1",
        runtime_execution_id="execution-1",
        states=(state,),
        model_attempts=(attempt,),
        component_entries=(
            *settled,
            TaskCostEntry(
                task_id="business-1",
                component=TaskCostComponent.TOOL,
                source_id="tool-intent-only",
                cost_usd=9.0,
                usage_known=True,
                execution_completed=False,
            ),
        ),
        session_index=index,
        outcomes=(outcome,),
    )
    assert report.business_task_id == "business-1"
    assert report.session_ids == ("session-1",)
    assert report.turn_count == 1
    assert report.attempt_count == 1
    assert report.recovery_count == 1
    assert report.outcome_id == "outcome-1"
    assert report.model_cost_usd == 0.5
    assert report.mcp_cost_usd == 0.3
    assert report.tool_cost_usd == 0.0
    assert report.recovery_cost_usd == 0.5
    assert report.metadata["tool_cost_settlement"] == (
        "completed_execution_only")


def test_tool_ledger_marks_missing_cost_as_unknown(
    tmp_path: Path,
) -> None:
    ledger = LocalTaskCostLedger(tmp_path / "task-costs.jsonl")
    entries = ledger.record_tool_execution(
        business_task_id="",
        runtime_execution_id="execution-unattributed",
        tool_call_id="tool-call-unknown",
        tool_name="run",
        result=ToolExecutionResult(content="ok", ended_at=1.0),
    )
    assert len(entries) == 1
    assert entries[0].usage_known is False
    assert entries[0].cost_usd == 0.0
    assert entries[0].business_task_id == ""
    assert entries[0].attribution_status is AttributionStatus.UNATTRIBUTED


def test_parent_child_modes_do_not_double_count() -> None:
    child = build_task_ledger_report(
        business_task_id="child",
        component_entries=(
            TaskCostEntry(
                task_id="child",
                component=TaskCostComponent.TOOL,
                source_id="tool-child",
                cost_usd=0.4,
            ),
        ),
    )
    parent_entries = (
        TaskCostEntry(
            task_id="parent",
            component=TaskCostComponent.MODEL,
            source_id="model-parent",
            cost_usd=0.6,
        ),
    )
    inclusive = build_task_ledger_report(
        business_task_id="parent",
        component_entries=parent_entries,
        child_reports=(child,),
        aggregation_mode=TaskAggregationMode.INCLUSIVE,
    )
    additive = build_task_ledger_report(
        business_task_id="parent",
        component_entries=parent_entries,
        child_reports=(child,),
        aggregation_mode=TaskAggregationMode.ADDITIVE,
    )
    assert inclusive.direct_known_cost_usd == 0.6
    assert inclusive.total_known_cost_usd == 1.0
    assert additive.direct_known_cost_usd == 0.6
    assert additive.total_known_cost_usd == 0.6
    assert inclusive.child_reports[0].task_id == "child"
