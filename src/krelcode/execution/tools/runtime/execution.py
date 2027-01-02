"""Tool execution runtimes with one normalized result contract."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import replace
from typing import Awaitable, Mapping, Optional, TypeVar

from krelcode.contracts.gateway_request import GatewayContext, MCPGatewayRequest
from krelcode.contracts.gateway_ports import MCPGatewayPort
from krelcode.contracts.json import JsonObject, JsonValueError, ensure_json_object
from krelcode.contracts.loop import WaitCondition
from krelcode.contracts.tool import ActionInterrupted, DurableTool, DurableToolOperation, DurableToolStatus, SideEffectKind, Tool, ToolContext, ToolExecutionRuntime, ToolResult
from krelcode.contracts.tool_execution import ActionResultStatus, ToolExecutionResult, ToolIntent, ToolResolverPort
from krelcode.core.messages import INVALID_ARGUMENTS_KEY
from krelcode.core.prompt_injection import contains_system_sentinel
from krelcode.core.tool_schema import validate_json_value, validate_tool_arguments
from krelcode.contracts.tool_execution import evaluate_outbound, tool_data_classification

_T = TypeVar("_T")


class _ToolTimeout(Exception):
    def __init__(self, timeout: float) -> None:
        super().__init__(f"tool timeout after {timeout:g}s")
        self.timeout = timeout


class _CallableToolResolver:
    def __init__(self, resolver: object) -> None:
        self._resolver = resolver

    def get_tool(self, name: str) -> Optional[Tool]:
        getter = getattr(self._resolver, "get", None)
        return getter(name) if callable(getter) else None


class _BaseToolRuntime:
    runtime = ToolExecutionRuntime.LOCAL

    def __init__(self, resolver: ToolResolverPort) -> None:
        self.resolver = resolver

    def supports(self, intent: ToolIntent) -> bool:
        return intent.runtime is self.runtime

    @staticmethod
    def _timeout_seconds(intent: ToolIntent) -> float:
        descriptor_timeout = float(
            getattr(intent.descriptor, "timeout_seconds", 0.0) or 0.0)
        if descriptor_timeout > 0:
            return descriptor_timeout
        action = intent.action
        return float(getattr(action, "timeout_seconds", 0.0) or 0.0) if action is not None else 0.0

    async def _await_with_timeout(
        self, intent: ToolIntent, awaitable: Awaitable[_T],
    ) -> _T:
        timeout = self._timeout_seconds(intent)
        if timeout <= 0:
            return await awaitable
        timeout_context = asyncio.timeout(timeout)
        try:
            async with timeout_context:
                return await awaitable
        except TimeoutError:
            if timeout_context.expired():
                raise _ToolTimeout(timeout) from None
            raise

    @staticmethod
    def _pre_side_effect(intent: ToolIntent) -> bool:
        descriptor = intent.descriptor
        if bool(descriptor.read_only):
            return True
        try:
            return SideEffectKind(descriptor.side_effect.kind) is SideEffectKind.NONE
        except (TypeError, ValueError):
            return False

    def _timeout_error(
        self, intent: ToolIntent, timeout: float,
    ) -> ToolExecutionResult:
        pre_side_effect = self._pre_side_effect(intent)
        phase = "before_side_effect" if pre_side_effect else "after_or_unknown"
        return ToolExecutionResult(
            content=(
                f"工具执行超时（>{timeout:g}s）: {intent.call.name}"),
            is_error=True,
            runtime=self.runtime,
            status=(
                ActionResultStatus.FAILURE
                if pre_side_effect else ActionResultStatus.UNKNOWN
            ),
            retryable=pre_side_effect,
            side_effect_observed=False,
            diagnostics=self._diagnostics(
                intent,
                error_kind="tool_timeout",
                timeout_seconds=round(timeout, 4),
                timeout_phase=phase,
                retryable=pre_side_effect,
                side_effect_state=(
                    "none" if pre_side_effect else "unknown"),
            ),
        )

    async def execute(self, intent: ToolIntent) -> ToolExecutionResult:
        if not self.supports(intent):
            return self._error(
                intent,
                f"工具 {intent.call.name} 被路由到不匹配的执行运行时",
                error_kind="runtime_mismatch",
            )
        if intent.call.has_invalid_arguments:
            return self._error(
                intent,
                "工具参数不是合法 JSON: "
                f"{intent.call.arguments[INVALID_ARGUMENTS_KEY]!r}",
                error_kind="invalid_arguments_json",
            )
        try:
            arguments = intent.arguments
        except JsonValueError as exc:
            return self._error(
                intent,
                f"工具参数不是合法 JSON: {exc}",
                error_kind="invalid_arguments_json",
            )

        tool = self.resolver.get_tool(intent.call.name)
        if tool is None:
            return self._error(
                intent,
                f"执行运行时未找到工具: {intent.call.name}",
                error_kind="tool_not_found",
            )
        if contains_system_sentinel(arguments):
            return self._error(
                intent,
                "工具参数包含系统指令 sentinel，已拒绝执行",
                error_kind="system_sentinel_leak",
            )
        validation_errors = validate_tool_arguments(
            intent.parameters, arguments)
        if validation_errors:
            rendered = [error.render() for error in validation_errors[:20]]
            if len(validation_errors) > 20:
                rendered.append(
                    f"…另有 {len(validation_errors) - 20} 个错误")
            return self._error(
                intent,
                f"工具参数校验失败: {intent.call.name}\n- "
                + "\n- ".join(rendered),
                error_kind="schema_validation",
            )

        if isinstance(tool, DurableTool):
            return await self._execute_durable(
                intent,
                tool,
                arguments,
            )

        try:
            raw = await self._await_with_timeout(
                intent, tool.execute(arguments, intent.context))
        except _ToolTimeout as exc:
            return self._timeout_error(intent, exc.timeout)
        except ActionInterrupted:
            raise
        except Exception as exc:
            return self._error(
                intent,
                f"工具执行出错: {type(exc).__name__}: {exc}",
                error_kind="runtime_exception",
                exception_type=type(exc).__name__,
            )
        if not isinstance(raw, ToolResult):
            return self._error(
                intent,
                f"工具返回了无效结果类型: {type(raw).__name__}",
                error_kind="invalid_result",
            )
        converted = ToolExecutionResult.from_tool_result(
            raw,
            runtime=self.runtime,
            diagnostics=self._diagnostics(intent),
        )
        return self._validate_output_schema(intent, converted) or converted

    async def _execute_durable(
        self,
        intent: ToolIntent,
        tool: DurableTool,
        arguments: JsonObject,
    ) -> ToolExecutionResult:
        ctx = intent.context
        operation: Optional[DurableToolOperation] = None
        recorded_view = ""
        wait_announced = False

        async def record_current(
            current: DurableToolOperation,
        ) -> DurableToolOperation:
            nonlocal recorded_view
            view = json.dumps(
                current.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            if view != recorded_view:
                await self._record_durable_operation(ctx, current)
                recorded_view = view
            return current

        try:
            operation = await tool.start(arguments, ctx)
            if not operation.request_digest:
                operation = replace(
                    operation,
                    request_digest=hashlib.sha256(json.dumps(
                        dict(arguments),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ).encode("utf-8")).hexdigest(),
                )
            operation = await record_current(operation)
            await self._announce_durable_wait(ctx, operation)
            wait_announced = not operation.resolved_status.terminal
            while not operation.resolved_status.terminal:
                now = time.time()
                if (
                    operation.deadline_at is not None
                    and now >= operation.deadline_at
                ):
                    operation = await tool.cancel(
                        operation.operation_id, ctx)
                    operation = await record_current(operation)
                    return self._error(
                        intent,
                        "长时工具操作已超时: "
                        f"{operation.operation_id}",
                        error_kind="durable_tool_timeout",
                        durable_operation=operation.to_dict(),
                    )
                delay = max(
                    0.05,
                    (operation.poll_after - now)
                    if operation.poll_after > now else 0.5,
                )
                deadline_delay = (
                    max(0.0, operation.deadline_at - now)
                    if operation.deadline_at is not None else delay
                )
                await asyncio.sleep(min(delay, deadline_delay, 60.0))
                next_operation = await tool.inspect(
                    operation.operation_id, ctx)
                if (
                    next_operation.resolved_status
                    is DurableToolStatus.UNKNOWN
                ):
                    next_operation = await tool.resume(
                        operation.operation_id, ctx)
                operation = _merge_durable_operation(
                    operation,
                    next_operation,
                )
                operation = await record_current(operation)
        except ActionInterrupted:
            if operation is not None:
                try:
                    cancelled = await tool.cancel(
                        operation.operation_id, ctx)
                    await record_current(cancelled)
                except Exception:
                    pass
            raise
        except Exception as exc:
            return self._error(
                intent,
                f"长时工具执行出错: {type(exc).__name__}: {exc}",
                error_kind="durable_tool_exception",
                exception_type=type(exc).__name__,
            )
        finally:
            if operation is not None and wait_announced:
                await self._announce_durable_resume(ctx, operation)

        assert operation is not None
        if operation.resolved_status is not DurableToolStatus.SUCCEEDED:
            return self._error(
                intent,
                operation.error or (
                    "长时工具操作结束但未成功: "
                    f"{operation.resolved_status.value}"),
                error_kind=(
                    f"durable_tool_{operation.resolved_status.value}"),
                durable_operation=operation.to_dict(),
            )
        if operation.result is None:
            return self._error(
                intent,
                "长时工具报告成功但没有返回结果",
                error_kind="durable_tool_missing_result",
                durable_operation=operation.to_dict(),
            )
        data = {
            **dict(operation.result.data),
            "durable_operation": operation.to_dict(),
        }
        converted = ToolExecutionResult.from_tool_result(
            ToolResult(
                content=operation.result.content,
                is_error=operation.result.is_error,
                data=ensure_json_object(
                    data, path="durable_tool.result.data"),
                blocks=operation.result.blocks,
            ),
            runtime=self.runtime,
            diagnostics=self._diagnostics(
                intent,
                durable_operation_id=operation.operation_id,
                durable_operation_status=operation.resolved_status.value,
            ),
        )
        return self._validate_output_schema(intent, converted) or converted

    async def _record_durable_operation(
        self,
        ctx: ToolContext,
        operation: DurableToolOperation,
    ) -> DurableToolOperation:
        await ctx.record_durable_operation(operation)
        return operation

    async def _announce_durable_wait(
        self,
        ctx: ToolContext,
        operation: DurableToolOperation,
    ) -> None:
        if operation.resolved_status.terminal:
            return
        await ctx.emit_waiting(
            WaitCondition(
                kind="external_operation",
                request_id=operation.operation_id,
                reason=(
                    f"durable tool {operation.tool_name} is "
                    f"{operation.resolved_status.value}"
                ),
                resume_token=operation.operation_id,
                deadline_at=operation.deadline_at,
                metadata={
                    "poll_after": operation.poll_after,
                    "external_ref": (
                        operation.external_ref.to_dict()
                        if operation.external_ref is not None else None
                    ),
                },
            ))

    async def _announce_durable_resume(
        self,
        ctx: ToolContext,
        operation: DurableToolOperation,
    ) -> None:
        if operation.resolved_status.terminal:
            await ctx.emit_resumed(operation.operation_id)

    def _validate_output_schema(
        self,
        intent: ToolIntent,
        result: ToolExecutionResult,
    ) -> Optional[ToolExecutionResult]:
        if not intent.descriptor.output_schema or result.is_error:
            return None
        output_errors = validate_json_value(
            dict(intent.descriptor.output_schema),
            _output_value(result),
        )
        if not output_errors:
            return None
        return self._error(
            intent,
            f"工具输出校验失败: {intent.call.name}\n- "
            + "\n- ".join(
                item.render() for item in output_errors[:20]),
            error_kind="output_schema_validation",
            output_schema_errors=[
                item.render() for item in output_errors[:20]],
        )

    def _diagnostics(
        self,
        intent: ToolIntent,
        **extra: object,
    ) -> Mapping[str, object]:
        return {
            "source": intent.descriptor.source.value,
            "runtime": self.runtime.value,
            **extra,
        }

    def _error(
        self,
        intent: ToolIntent,
        content: str,
        *,
        error_kind: str,
        **extra: object,
    ) -> ToolExecutionResult:
        return ToolExecutionResult(
            content=content,
            is_error=True,
            runtime=self.runtime,
            diagnostics=self._diagnostics(
                intent,
                error_kind=error_kind,
                **extra,
            ),
        )


class LocalToolRuntime(_BaseToolRuntime):
    """Execute in-process tools without a remote protocol boundary."""

    runtime = ToolExecutionRuntime.LOCAL


class MCPRuntime(_BaseToolRuntime):
    """Execute MCP-adapter tools while keeping wire details below the agent."""

    runtime = ToolExecutionRuntime.MCP

    def __init__(
        self,
        resolver: ToolResolverPort,
        *,
        gateway: Optional[MCPGatewayPort] = None,
    ) -> None:
        super().__init__(resolver)
        self.gateway = gateway

    async def execute(self, intent: ToolIntent) -> ToolExecutionResult:
        if self.gateway is None:
            return await super().execute(intent)
        if not self.supports(intent):
            return self._error(
                intent,
                f"工具 {intent.call.name} 被路由到不匹配的执行运行时",
                error_kind="runtime_mismatch",
            )
        if intent.call.has_invalid_arguments:
            return self._error(
                intent,
                "工具参数不是合法 JSON: "
                f"{intent.call.arguments[INVALID_ARGUMENTS_KEY]!r}",
                error_kind="invalid_arguments_json",
            )
        try:
            arguments = intent.arguments
        except JsonValueError as exc:
            return self._error(
                intent,
                f"工具参数不是合法 JSON: {exc}",
                error_kind="invalid_arguments_json",
            )
        if contains_system_sentinel(arguments):
            return self._error(
                intent,
                "工具参数包含系统指令 sentinel，已拒绝执行",
                error_kind="system_sentinel_leak",
            )
        tool = self.resolver.get_tool(intent.call.name)
        if tool is None:
            return self._error(
                intent,
                f"执行运行时未找到工具: {intent.call.name}",
                error_kind="tool_not_found",
            )
        adapter = getattr(tool, "adapt_result", None)
        remote_name = str(getattr(tool, "remote_name", "") or "")
        schema = getattr(tool, "schema", None)
        if not callable(adapter) or not remote_name or schema is None:
            return await super().execute(intent)
        if bool(getattr(schema, "rejected", False)):
            return self._error(
                intent,
                "MCP tool inputSchema was rejected by local safety policy",
                error_kind="schema_rejected",
            )
        validation_errors = validate_tool_arguments(
            intent.parameters, arguments)
        if validation_errors:
            return self._error(
                intent,
                f"工具参数校验失败: {intent.call.name}\n- "
                + "\n- ".join(
                    item.render() for item in validation_errors[:20]),
                error_kind="schema_validation",
            )
        outbound = await evaluate_outbound(
            intent.context.services.outbound_data_guard,
            channel="mcp_call",
            destination=str(intent.descriptor.mcp_server or ""),
            payload=arguments,
            tool_name=intent.call.name,
            task_id=(
                intent.action.task_id
                if intent.action is not None else ""),
            environment_id=(
                intent.context.environment_id
                or str(intent.context.runtime.workspace_id or "")
            ),
            classification=tool_data_classification(intent.descriptor),
        )
        if not outbound.allowed:
            return self._error(
                intent,
                f"MCP 出站数据策略拒绝: {outbound.reason}",
                error_kind="outbound_data_denied",
                outbound_data_decision=outbound.to_dict(),
            )
        action = intent.action
        metadata: dict[str, object] = {}
        if intent.context.runtime.mcp_allowlist is not None:
            metadata["mcp_servers"] = tuple(
                sorted(intent.context.runtime.mcp_allowlist))
        if intent.context.runtime.tool_allowlist is not None:
            metadata["mcp_tool_allowlist"] = tuple(
                sorted(intent.context.runtime.tool_allowlist))
        gateway_request = MCPGatewayRequest(
            context=GatewayContext(
                request_id=(
                    action.action_id
                    if action is not None
                    else f"mcp-{intent.call.id or intent.call.name}"
                ),
                principal_id=action.actor_id if action is not None else "",
                trace_id=str(intent.context.runtime.turn_id or ""),
                turn_id=str(intent.context.runtime.turn_id or ""),
                task_id=(
                    action.task_id if action is not None else ""),
                execution_id=(
                    f"execution:{action.task_id}:"
                    f"{intent.context.runtime.execution_epoch}"
                    if action is not None and action.task_id else ""
                ),
                workspace_id=str(
                    intent.context.runtime.workspace_id or ""),
                agent_id=str(
                    intent.context.runtime.capability_grant.metadata.get(
                        "agent_id", "")
                    if intent.context.runtime.capability_grant is not None
                    else ""
                ),
                tool_call_id=str(intent.call.id or ""),
                metadata=metadata,
            ),
            server=str(intent.descriptor.mcp_server or ""),
            tool=intent.call.name,
            arguments=arguments,
            remote_tool=remote_name,
            tool_call_id=str(intent.call.id or ""),
        )
        try:
            gateway_result = await self._await_with_timeout(
                intent, self.gateway.execute(gateway_request))
        except _ToolTimeout as exc:
            return self._timeout_error(intent, exc.timeout)
        if not gateway_result.allowed:
            return self._error(
                intent,
                f"MCP Gateway 拒绝调用: {gateway_result.reason}",
                error_kind="mcp_gateway_denied",
                audit_id=gateway_result.audit_id,
            )
        if not gateway_result.succeeded:
            return self._error(
                intent,
                f"MCP Gateway 调用失败: {gateway_result.reason}",
                error_kind="mcp_gateway_error",
                audit_id=gateway_result.audit_id,
            )
        if not isinstance(gateway_result.result, Mapping):
            return self._error(
                intent,
                "MCP Gateway 返回了无效结果类型",
                error_kind="invalid_result",
                audit_id=gateway_result.audit_id,
            )
        raw = adapter(gateway_result.result)
        if not isinstance(raw, ToolResult):
            return self._error(
                intent,
                f"工具返回了无效结果类型: {type(raw).__name__}",
                error_kind="invalid_result",
            )
        converted = ToolExecutionResult.from_tool_result(
            raw,
            runtime=self.runtime,
            diagnostics=self._diagnostics(
                intent,
                gateway_audit_id=gateway_result.audit_id,
            ),
        )
        return self._validate_output_schema(intent, converted) or converted

    def _diagnostics(
        self,
        intent: ToolIntent,
        **extra: object,
    ) -> Mapping[str, object]:
        return {
            **super()._diagnostics(intent, **extra),
            "mcp_server": intent.descriptor.mcp_server or "",
        }


class SandboxRuntime(_BaseToolRuntime):
    """Execute process-capable local tools through Sandbox-aware contexts."""

    runtime = ToolExecutionRuntime.SANDBOX

    def _diagnostics(
        self,
        intent: ToolIntent,
        **extra: object,
    ) -> Mapping[str, object]:
        sandbox = intent.context.sandbox
        return {
            **super()._diagnostics(intent, **extra),
            "sandbox_enabled": intent.context.sandbox_enabled,
            "sandbox_backend": (
                str(getattr(sandbox, "backend", "none"))
                if sandbox is not None else "none"
            ),
        }


class RemoteRuntime(_BaseToolRuntime):
    """Execute tools whose implementation lives behind a remote service."""

    runtime = ToolExecutionRuntime.REMOTE


def resolver_from_registry(registry: object) -> ToolResolverPort:
    return _CallableToolResolver(registry)


def _output_value(result: ToolExecutionResult) -> object:
    if result.data:
        return dict(result.data)
    text = result.content.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _merge_durable_operation(
    previous: DurableToolOperation,
    current: DurableToolOperation,
) -> DurableToolOperation:
    return replace(
        current,
        request_digest=current.request_digest or previous.request_digest,
        external_ref=current.external_ref or previous.external_ref,
        deadline_at=(
            current.deadline_at
            if current.deadline_at is not None
            else previous.deadline_at
        ),
    )


__all__ = [
    "LocalToolRuntime",
    "MCPRuntime",
    "RemoteRuntime",
    "SandboxRuntime",
    "resolver_from_registry",
]
