"""Deterministic fault-injection checks for core reliability controls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest

from krelcode.contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalGrantConsumptionStatus,
)
from krelcode.contracts.recovery import SagaStatus, SagaStepStatus
from krelcode.contracts.tool import (
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
)
from krelcode.contracts.tool_execution import (
    ActionResultStatus,
    ToolExecutionResult,
    ToolIntent,
)
from krelcode.core.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
)
from krelcode.core.errors import LLMError
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.base import (
    EvidenceChannel,
    LLMEvent,
    ProviderCapabilities,
    StreamFinished,
    TextDelta,
    ToolSpec,
)
from krelcode.decision.llm.retry import RetryPolicy, RetryingProvider
from krelcode.execution.tools.runtime.router import ExecutionRuntimeRouter
from krelcode.scheduling.runtime.execution import (
    SagaCoordinator,
    SagaStepHandler,
)
from krelcode.state.storage.approval_consumptions import (
    LocalApprovalGrantConsumptionStore,
)
from krelcode.state.storage.recovery_bundle_store import InMemorySagaStore


def test_injected_tool_faults_open_breaker_then_recover(tmp_path: Path) -> None:
    now = [10.0]

    class FaultyRuntime:
        runtime = ToolExecutionRuntime.LOCAL

        def __init__(self) -> None:
            self.calls = 0

        def supports(self, intent: ToolIntent) -> bool:
            del intent
            return True

        async def execute(self, intent: ToolIntent) -> ToolExecutionResult:
            del intent
            self.calls += 1
            if self.calls <= 2:
                return ToolExecutionResult(
                    content="injected timeout",
                    is_error=True,
                    runtime=ToolExecutionRuntime.LOCAL,
                    status=ActionResultStatus.FAILURE,
                    diagnostics={
                        "error_kind": "timeout",
                        "retryable": True,
                    },
                )
            return ToolExecutionResult(
                content="ok",
                is_error=False,
                runtime=ToolExecutionRuntime.LOCAL,
                status=ActionResultStatus.SUCCESS,
            )

    class Resolver:
        def get_tool(self, name: str):
            del name
            return None

    runtime = FaultyRuntime()
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=2,
            recovery_timeout=30.0,
            success_threshold=1,
        ),
        clock=lambda: now[0],
    )
    router = ExecutionRuntimeRouter(
        resolver=Resolver(),
        runtimes={ToolExecutionRuntime.LOCAL: runtime},
        breaker=breaker,
    )
    intent = ToolIntent(
        call=ToolCall("c1", "faulty_tool", {}),
        descriptor=ToolDescriptor(read_only=True),
        parameters={},
        context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
    )
    assert asyncio.run(router.execute(intent)).diagnostics[
        "error_kind"] == "timeout"
    assert asyncio.run(router.execute(intent)).diagnostics[
        "error_kind"] == "timeout"
    blocked = asyncio.run(router.execute(intent))
    assert blocked.diagnostics["error_kind"] == "circuit_open"
    assert runtime.calls == 2
    now[0] = 41.0
    recovered = asyncio.run(router.execute(intent))
    assert recovered.is_error is False
    assert runtime.calls == 3


class _FaultyProvider:
    name = "faulty"
    model = "faulty-model"
    capabilities = ProviderCapabilities()

    def __init__(self) -> None:
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        del messages, tools, evidence
        self.calls += 1
        if self.calls == 1:
            raise LLMError("network connection lost")
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            usage={"input_tokens": 1, "output_tokens": 1},
        )


def test_injected_llm_transient_fault_retries_bounded_with_jitter() -> None:
    provider = _FaultyProvider()
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    wrapped = RetryingProvider(
        provider,
        RetryPolicy(max_retries=3, base_delay=1.0, backoff=2.0),
        sleep=sleep,
        jitter=lambda: 0.5,
    )

    async def collect() -> list[str]:
        return [
            type(event).__name__
            async for event in wrapped.stream([Message.user("hi")])
        ]

    events = asyncio.run(collect())
    assert provider.calls == 2
    assert wrapped.retry_count == 1
    assert delays == [0.5]
    assert events == ["TextDelta", "StreamFinished"]


def test_approval_consumption_is_shared_across_store_instances(
    tmp_path: Path,
) -> None:
    path = tmp_path / "approval-consumptions.json"
    first = LocalApprovalGrantConsumptionStore(path)
    second = LocalApprovalGrantConsumptionStore(path)
    first.reserve(
        grant_id="grant-1",
        case_id="case-1",
        action_id="action-1",
        idempotency_key="idem-1",
    )
    with pytest.raises(ApprovalConsumptionConflict):
        second.reserve(
            grant_id="grant-1",
            case_id="case-1",
            action_id="action-1",
            idempotency_key="idem-1",
        )
    first.settle(
        "grant-1",
        status=ApprovalGrantConsumptionStatus.UNKNOWN_HOLD,
        result_digest="digest-1",
    )
    with pytest.raises(ApprovalConsumptionConflict):
        second.reserve(
            grant_id="grant-1",
            case_id="case-1",
            action_id="action-1",
            idempotency_key="idem-1",
        )
    assert second.get("grant-1") is not None
    assert second.get("grant-1").status == "unknown_hold"


def test_injected_crash_after_saga_checkpoint_resumes_without_replay() -> None:
    executed: list[str] = []

    class CrashStore(InMemorySagaStore):
        def __init__(self) -> None:
            super().__init__()
            self.saves = 0

        def save(self, saga):
            self.saves += 1
            result = super().save(saga)
            if self.saves == 7:
                raise RuntimeError("injected crash")
            return result

    async def record(name: str) -> str:
        executed.append(name)
        return name

    handlers = [
        SagaStepHandler("s1", execute=lambda: record("s1")),
        SagaStepHandler("s2", execute=lambda: record("s2")),
    ]
    store = CrashStore()
    coordinator = SagaCoordinator(store)
    with pytest.raises(RuntimeError, match="injected crash"):
        asyncio.run(coordinator.run("saga-chaos", handlers))
    saved = store.load("saga-chaos")
    assert saved is not None
    assert saved.step("s1").status is SagaStepStatus.COMPLETED
    assert saved.step("s2").status is SagaStepStatus.PENDING
    resumed = asyncio.run(coordinator.run("saga-chaos", handlers))
    assert resumed.status is SagaStatus.COMPLETED
    assert executed == ["s1", "s2"]
    assert "saga_resumed" in [item.event_type for item in resumed.log]
