"""Deterministic route from a normalized ToolIntent to one runtime."""

from __future__ import annotations

import time
from typing import Mapping, Optional

from krelcode.contracts.tool import ToolExecutionRuntime
from krelcode.contracts.tool_execution import (
    ActionResultStatus,
    ExecutionRuntimePort,
    ToolExecutionResult,
    ToolIntent,
    ToolResolverPort,
)
from krelcode.core.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitBreakerSnapshot,
)
from .execution import (
    LocalToolRuntime,
    MCPRuntime,
    RemoteRuntime,
    SandboxRuntime,
    resolver_from_registry,
)


class ExecutionRuntimeRouter:
    """Route intents without exposing concrete tool storage to the agent."""

    def __init__(
        self,
        resolver: ToolResolverPort,
        *,
        runtimes: Optional[Mapping[
            ToolExecutionRuntime, ExecutionRuntimePort]] = None,
        breaker: Optional[CircuitBreaker] = None,
    ) -> None:
        self.breaker = breaker or CircuitBreaker(CircuitBreakerConfig(
            failure_threshold=5,
            recovery_timeout=30.0,
            success_threshold=2,
        ))
        self._runtimes = dict(runtimes or {
            ToolExecutionRuntime.LOCAL: LocalToolRuntime(resolver),
            ToolExecutionRuntime.MCP: MCPRuntime(resolver),
            ToolExecutionRuntime.SANDBOX: SandboxRuntime(resolver),
            ToolExecutionRuntime.REMOTE: RemoteRuntime(resolver),
        })

    def breaker_snapshots(self) -> tuple[CircuitBreakerSnapshot, ...]:
        return self.breaker.snapshots()

    def supports(self, intent: ToolIntent) -> bool:
        runtime = self._runtimes.get(intent.runtime)
        return runtime is not None and runtime.supports(intent)

    async def execute(self, intent: ToolIntent) -> ToolExecutionResult:
        runtime = self._runtimes.get(intent.runtime)
        if runtime is None:
            return ToolExecutionResult(
                content=(
                    f"工具执行运行时不可用: {intent.runtime.value}"
                    f"（工具: {intent.call.name}）"
                ),
                is_error=True,
                runtime=intent.runtime,
                diagnostics={
                    "source": intent.descriptor.source.value,
                    "runtime": intent.runtime.value,
                    "error_kind": "runtime_unavailable",
                },
            )
        key = f"tool:{intent.runtime.value}:{intent.call.name}"
        if not self.breaker.try_acquire(key):
            snapshot = self.breaker.snapshot(key)
            return ToolExecutionResult(
                content=(
                    f"工具熔断器开启: {intent.call.name}"
                    f"（{snapshot.state.value}，"
                    f"retry_after={snapshot.retry_after_seconds:g}s）"
                ),
                is_error=True,
                runtime=intent.runtime,
                status=ActionResultStatus.FAILURE,
                diagnostics={
                    "source": intent.descriptor.source.value,
                    "runtime": intent.runtime.value,
                    "error_kind": "circuit_open",
                    "circuit_state": snapshot.state.value,
                    "retry_after_seconds": snapshot.retry_after_seconds,
                },
            )
        started = time.monotonic()
        try:
            result = await runtime.execute(intent)
        except BaseException as exc:
            self.breaker.record_failure(
                key, exc if isinstance(exc, Exception) else None)
            raise
        latency_ms = (time.monotonic() - started) * 1000.0
        if result.is_error and _transient_tool_failure(result):
            self.breaker.record_failure(key)
        else:
            self.breaker.record_success(key, latency_ms=latency_ms)
        return result


_TRANSIENT_TOOL_ERROR_KINDS = frozenset({
    "runtime_exception",
    "timeout",
    "connection_error",
    "rate_limited",
    "mcp_timeout",
    "mcp_connection_error",
})


def _transient_tool_failure(result: ToolExecutionResult) -> bool:
    if result.diagnostics.get("retryable") is True:
        return True
    return (
        str(result.diagnostics.get("error_kind") or "")
        in _TRANSIENT_TOOL_ERROR_KINDS
    )


__all__ = ["ExecutionRuntimeRouter"]


def build_execution_runtime_router(
    registry: object,
    *,
    breaker: Optional[CircuitBreaker] = None,
) -> ExecutionRuntimeRouter:
    """Build the default runtime router from a tool registry port."""
    return ExecutionRuntimeRouter(
        resolver_from_registry(registry), breaker=breaker)
