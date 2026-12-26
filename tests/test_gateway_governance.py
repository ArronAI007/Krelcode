"""Gateway correlation, settlement, streaming metrics and strict mode."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace

import pytest

from krelcode.contracts.gateway_decision import (
    GatewayDependencyMode,
    QuotaReservationStatus,
    TenantQuota,
)
from krelcode.contracts.gateway_request import GatewayContext, MCPGatewayRequest
from krelcode.core.messages import Message
from krelcode.scheduling.gateway.audit import GatewayAuditUnavailable, InMemoryGatewayAudit, NullGatewayAudit
from krelcode.scheduling.gateway.health import LocalProviderHealth
from krelcode.scheduling.gateway.llm import LLMGateway, LLMGatewayDenied
from krelcode.scheduling.gateway.mcp import MCPGateway
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, ProviderCapabilities, StreamFinished, TextDelta, ToolSpec


class GatewayProvider:
    def __init__(
        self,
        name: str,
        *,
        capabilities: ProviderCapabilities | None = None,
        delay: float = 0.0,
        fail_before: bool = False,
        fail_after_text: bool = False,
    ) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.capabilities = capabilities or ProviderCapabilities()
        self.delay = delay
        self.fail_before = fail_before
        self.fail_after_text = fail_after_text
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        if self.fail_before:
            raise RuntimeError("provider unavailable")
        if self.delay:
            await asyncio.sleep(self.delay)
        yield TextDelta("ok")
        if self.fail_after_text:
            raise RuntimeError("stream interrupted")
        if self.delay:
            await asyncio.sleep(self.delay)
        yield StreamFinished(
            Message.assistant("ok"),
            usage={
                "input_tokens": 2,
                "output_tokens": 1,
                "total_tokens": 3,
            },
        )


class _MCPClient:
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
    ) -> Mapping[str, object]:
        return {"name": name, "arguments": arguments}


class _Supervisor:
    def __init__(self) -> None:
        self.clients = {"github": _MCPClient()}

    async def authorize(self, name: str) -> None:
        return None

    def status(self) -> Sequence[Mapping[str, object]]:
        return ({"name": "github", "alive": True},)


def _context() -> GatewayContext:
    return GatewayContext(
        request_id="request-1",
        tenant_id="tenant-a",
        principal_id="alice",
        task_id="task-a",
        turn_id="turn-a",
        execution_id="execution-a",
        workspace_id="workspace-a",
        agent_id="agent-a",
        metadata={"max_output_tokens": 50},
    )


def test_llm_gateway_records_correlation_ttft_idle_and_settles_usage() -> None:
    provider = GatewayProvider("primary", delay=0.01)
    audit = InMemoryGatewayAudit()
    metrics = InMemoryGatewayMetrics()
    quota = InMemoryTenantQuota(TenantQuota(
        max_concurrent=2,
        max_requests_per_minute=10,
        max_tokens_per_minute=100,
    ))
    gateway = LLMGateway(
        {"primary": provider},
        quota=quota,
        audit=audit,
        metrics=metrics,
    )

    async def run() -> None:
        async for _event in gateway.stream(
            [Message.user("hello")],
            context=_context(),
        ):
            pass

    asyncio.run(run())

    stream = metrics.records[0]
    assert stream.correlation.request_id == "request-1"
    assert stream.correlation.task_id == "task-a"
    assert stream.correlation.agent_id == "agent-a"
    assert stream.ttft_ms is not None and stream.ttft_ms >= 0
    assert stream.max_stream_idle_ms >= 0
    assert stream.input_tokens == 2
    assert stream.output_tokens == 1
    assert stream.reservation_id
    reservation = quota.reservation(stream.reservation_id)
    assert reservation is not None
    assert reservation.status is QuotaReservationStatus.SETTLED
    assert reservation.actual_tokens == 3
    assert quota.snapshot("tenant-a")["tokens_in_window"] == 3
    complete = next(
        item for item in audit.records if item.action == "llm.complete")
    assert complete.correlation.to_dict() == stream.correlation.to_dict()
    assert complete.evaluation_trace["final_decision"] == "succeeded"
    assert [
        step["stage"]
        for step in complete.evaluation_trace["steps"]
    ] == ["authentication", "authority", "budget", "execution"]
    budget_step = complete.evaluation_trace["steps"][2]
    assert budget_step["reservation_id"]


def test_stream_error_is_recorded_after_partial_output() -> None:
    provider = GatewayProvider("primary", fail_after_text=True)
    metrics = InMemoryGatewayMetrics()
    audit = InMemoryGatewayAudit()
    gateway = LLMGateway(
        {"primary": provider},
        metrics=metrics,
        audit=audit,
    )

    async def run() -> None:
        with pytest.raises(RuntimeError, match="stream interrupted"):
            async for _event in gateway.stream(
                [Message.user("hello")],
                context=_context(),
            ):
                pass

    asyncio.run(run())
    metrics_value = metrics.records[0]
    assert metrics_value.outcome == "error"
    assert metrics_value.emitted_before_error is True
    assert metrics_value.error_type == "RuntimeError"
    assert metrics_value.ttft_ms is not None
    error = next(
        item for item in audit.records if item.action == "llm.error")
    assert error.evaluation_trace["final_decision"] == "failed"


def test_llm_execution_audit_failure_does_not_retry_provider() -> None:
    class PostExecutionAudit:
        @property
        def available(self) -> bool:
            return True

        def record(
            self,
            _layer: object,
            _context: object,
            action: str,
            _decision: object,
            _metadata: object,
            **_kwargs: object,
        ) -> None:
            if action == "llm.complete":
                raise OSError("audit disk unavailable after execution")

    provider = GatewayProvider("primary")
    gateway = LLMGateway(
        {"primary": provider},
        audit=PostExecutionAudit(),  # type: ignore[arg-type]
        quota=InMemoryTenantQuota(),
        request_policy=lambda _request: (True, ""),
        dependency_mode=GatewayDependencyMode.STRICT,
    )

    async def collect() -> list[LLMEvent]:
        return [
            event async for event in gateway.stream(
                [Message.user("hello")],
                context=_context(),
            )
        ]

    events = asyncio.run(collect())

    assert isinstance(events[-1], StreamFinished)
    assert provider.calls == 1
    assert "OSError" in gateway.last_execution_audit_error


def test_stream_idle_timeout_is_observable() -> None:
    provider = GatewayProvider("slow", delay=0.05)
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"slow": provider},
        metrics=metrics,
        stream_idle_timeout_seconds=0.01,
    )

    async def run() -> None:
        with pytest.raises(asyncio.TimeoutError):
            async for _event in gateway.stream(
                [Message.user("hello")],
                context=_context(),
            ):
                pass

    asyncio.run(run())
    metrics_value = metrics.records[0]
    assert metrics_value.outcome == "error"
    assert metrics_value.error_type == "StreamIdleTimeout"
    assert metrics_value.termination == "idle_timeout"
    assert metrics_value.emitted_before_error is False


def test_quota_settles_reservation_and_enforces_cumulative_task_cost() -> None:
    quota = InMemoryTenantQuota(TenantQuota(
        max_cost_usd_per_task=1.0,
    ))
    first = quota.reserve(
        "tenant-a",
        cost_usd=0.6,
        task_id="task-a",
    )
    second = quota.reserve(
        "tenant-a",
        cost_usd=0.6,
        task_id="task-a",
    )
    other = quota.reserve(
        "tenant-a",
        cost_usd=0.6,
        task_id="task-b",
    )
    assert first.allowed
    assert second.allowed is False
    assert other.allowed
    reservation_id = str(first.metadata["reservation_id"])
    settled = quota.settle(
        reservation_id,
        tokens=4,
        cost_usd=0.4,
    )
    assert settled.status is QuotaReservationStatus.SETTLED
    assert settled.actual_cost_usd == 0.4


def test_capability_and_health_filter_provider_fallback() -> None:
    primary = GatewayProvider(
        "primary",
        capabilities=ProviderCapabilities(
            context_window_tokens=10,
            supported_models=("primary-model",),
            capability_tags=("tools",),
        ),
    )
    fallback = GatewayProvider(
        "fallback",
        capabilities=ProviderCapabilities(
            context_window_tokens=10_000,
            supported_models=("*",),
            capability_tags=("tools", "reasoning"),
        ),
    )
    unhealthy = GatewayProvider(
        "unhealthy",
        capabilities=ProviderCapabilities(
            context_window_tokens=10_000,
            supported_models=("*",),
            capability_tags=("tools", "reasoning"),
        ),
    )
    health = LocalProviderHealth(failure_threshold=1)
    health.record_failure("unhealthy", RuntimeError("down"))
    gateway = LLMGateway(
        {
            "primary": primary,
            "unhealthy": unhealthy,
            "fallback": fallback,
        },
        default_provider="primary",
        fallback_providers=("unhealthy", "fallback"),
        health=health,
    )
    context = GatewayContext(
        request_id="request-2",
        metadata={
            "max_output_tokens": 100,
            "required_provider_capabilities": ["reasoning"],
        },
    )

    async def run(context_value: GatewayContext) -> None:
        async for _event in gateway.stream(
            [Message.user("hello")],
            context=context_value,
        ):
            pass

    asyncio.run(run(context))
    assert primary.calls == 0
    assert unhealthy.calls == 0
    assert fallback.calls == 1


def test_strict_mode_fails_closed_for_missing_dependencies() -> None:
    provider = GatewayProvider("primary")
    strict_gateway = LLMGateway(
        {"primary": provider},
        audit=NullGatewayAudit(),
        quota=InMemoryTenantQuota(),
        request_policy=lambda _request: (True, ""),
        dependency_mode=GatewayDependencyMode.STRICT,
    )
    with pytest.raises(LLMGatewayDenied, match="audit"):
        asyncio.run(_drain(strict_gateway, _context()))

    mcp = MCPGateway(
        _Supervisor(),
        audit=InMemoryGatewayAudit(),
        quota=InMemoryTenantQuota(),
        dependency_mode=GatewayDependencyMode.STRICT,
    )
    result = asyncio.run(mcp.execute(MCPGatewayRequest(
        context=_context(),
        server="github",
        tool="search",
    )))
    assert result.allowed is False
    assert "tool policy" in result.reason


def test_strict_mode_propagates_audit_write_failure_before_provider() -> None:
    class BrokenAudit:
        @property
        def available(self) -> bool:
            return True

        def record(self, *_args: object, **_kwargs: object) -> None:
            raise OSError("audit disk unavailable")

    provider = GatewayProvider("primary")
    gateway = LLMGateway(
        {"primary": provider},
        audit=BrokenAudit(),  # type: ignore[arg-type]
        quota=InMemoryTenantQuota(),
        request_policy=lambda _request: (True, ""),
        dependency_mode=GatewayDependencyMode.STRICT,
    )

    with pytest.raises(GatewayAuditUnavailable):
        asyncio.run(_drain(gateway, _context()))
    assert provider.calls == 0


def test_mcp_audit_uses_tool_call_correlation() -> None:
    audit = InMemoryGatewayAudit()
    gateway = MCPGateway(
        _Supervisor(),
        allowed_tools={"github": {"search"}},
        audit=audit,
        quota=InMemoryTenantQuota(),
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=_context(),
        server="github",
        tool="search",
        tool_call_id="tool-call-1",
    )))

    assert result.allowed
    complete = next(
        item for item in audit.records if item.action == "mcp.complete")
    assert complete.correlation.task_id == "task-a"
    assert complete.correlation.agent_id == "agent-a"
    assert complete.correlation.tool_call_id == "tool-call-1"
    assert complete.evaluation_trace["final_decision"] == "succeeded"
    assert [
        step["stage"]
        for step in complete.evaluation_trace["steps"]
    ] == ["authentication", "authority", "budget", "execution"]
    assert complete.evaluation_trace["steps"][2]["reservation_id"]
    assert any(
        step["stage"] == "execution"
        and step["metadata"]["result_digest"]
        for step in complete.evaluation_trace["steps"]
    )


def test_mcp_trace_retains_approval_stage_from_verified_context() -> None:
    audit = InMemoryGatewayAudit()
    gateway = MCPGateway(
        _Supervisor(),
        allowed_tools={"github": {"search"}},
        audit=audit,
    )
    context = _context()
    context = replace(
        context,
        metadata={
            **dict(context.metadata),
            "approval_case_id": "approval-case-1",
            "approval_status": "approved",
        },
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=context,
        server="github",
        tool="search",
    )))

    assert result.succeeded
    complete = next(
        item for item in audit.records if item.action == "mcp.complete")
    approval = next(
        step for step in complete.evaluation_trace["steps"]
        if step["stage"] == "approval")
    assert approval["approval_case_id"] == "approval-case-1"
    assert approval["decision"] == "approved"


def test_mcp_execution_audit_failure_preserves_success_result() -> None:
    class PostExecutionAudit:
        @property
        def available(self) -> bool:
            return True

        def record(
            self,
            _layer: object,
            _context: object,
            action: str,
            _decision: object,
            _metadata: object,
            **_kwargs: object,
        ) -> None:
            if action == "mcp.complete":
                raise OSError("audit disk unavailable after execution")

    gateway = MCPGateway(
        _Supervisor(),
        allowed_tools={"github": {"search"}},
        audit=PostExecutionAudit(),  # type: ignore[arg-type]
        quota=InMemoryTenantQuota(),
        tool_policy=lambda _request: True,
        dependency_mode=GatewayDependencyMode.STRICT,
    )

    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=_context(),
        server="github",
        tool="search",
    )))

    assert result.allowed
    assert result.succeeded
    assert result.metadata["execution_status"] == "succeeded"
    assert "OSError" in str(result.metadata["execution_audit_error"])


def test_mcp_dependency_rejection_is_audited() -> None:
    audit = InMemoryGatewayAudit()
    gateway = MCPGateway(
        _Supervisor(),
        audit=audit,
        quota=InMemoryTenantQuota(),
        dependency_mode=GatewayDependencyMode.STRICT,
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=_context(),
        server="github",
        tool="search",
    )))
    assert result.allowed is False
    assert "tool policy" in result.reason
    assert audit.records[-1].action == "mcp.dependency_deny"


def test_mcp_enterprise_rejects_local_identity() -> None:
    audit = InMemoryGatewayAudit()
    gateway = MCPGateway(
        _Supervisor(),
        allowed_tools={"github": {"search"}},
        quota=InMemoryTenantQuota(),
        audit=audit,
        enterprise_mode=True,
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="local-mcp"),
        server="github",
        tool="search",
    )))
    assert result.allowed is False
    assert "local identity" in result.reason
    assert audit.records[-1].action == "mcp.auth_deny"


def test_llm_enterprise_rejects_local_identity_and_audits() -> None:
    provider = GatewayProvider("primary")
    audit = InMemoryGatewayAudit()
    gateway = LLMGateway(
        {"primary": provider},
        audit=audit,
        enterprise_mode=True,
    )
    with pytest.raises(LLMGatewayDenied, match="local"):
        asyncio.run(_drain(
            gateway,
            GatewayContext(request_id="local-llm"),
        ))
    assert provider.calls == 0
    assert audit.records[-1].action == "llm.identity_deny"


async def _drain(
    gateway: LLMGateway,
    context: GatewayContext,
) -> None:
    async for _event in gateway.stream(
        [Message.user("hello")],
        context=context,
    ):
        pass
