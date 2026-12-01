"""Tool execution runtimes with one normalized result contract."""

from __future__ import annotations

import json
from typing import Mapping, Optional

from ...contracts.gateway import (
    GatewayContext,
    MCPGatewayPort,
    MCPGatewayRequest,
)
from ...contracts.json import JsonValueError
from ...contracts.tool import (
    ActionInterrupted,
    Tool,
    ToolExecutionRuntime,
    ToolResult,
)
from ...contracts.tool_execution import (
    ToolExecutionResult,
    ToolIntent,
    ToolResolverPort,
)
from ...core.messages import INVALID_ARGUMENTS_KEY
from ..schema import validate_json_value, validate_tool_arguments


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

        try:
            raw = await tool.execute(arguments, intent.context)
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
        action = intent.action
        metadata: dict[str, object] = {}
        if intent.context.runtime.mcp_allowlist is not None:
            metadata["mcp_servers"] = tuple(
                sorted(intent.context.runtime.mcp_allowlist))
        if intent.context.runtime.tool_allowlist is not None:
            metadata["mcp_tool_allowlist"] = tuple(
                sorted(intent.context.runtime.tool_allowlist))
        gateway_result = await self.gateway.execute(MCPGatewayRequest(
            context=GatewayContext(
                request_id=(
                    action.action_id
                    if action is not None
                    else f"mcp-{intent.call.id or intent.call.name}"
                ),
                tenant_id=action.tenant_id if action is not None else "",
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
        ))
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


__all__ = [
    "LocalToolRuntime",
    "MCPRuntime",
    "RemoteRuntime",
    "SandboxRuntime",
    "resolver_from_registry",
]
