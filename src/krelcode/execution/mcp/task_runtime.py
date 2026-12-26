"""Task-scoped MCP server instances bound to one Environment."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, cast

from krelcode.contracts.json import JsonObject
from krelcode.contracts.environment import EnvironmentInstance
from krelcode.contracts.environment_models import EnvironmentContract, SecretDelivery
from krelcode.contracts.mcp_context import MCPHealthStatus
from krelcode.contracts.tool import ToolDescriptor, ToolSource
from krelcode.contracts.tool_catalog_control import ToolRegistryPort
from .client import MCPClient, MCPServerConfig
from .health import build_mcp_health_snapshot
from .security import harden_untrusted_text
from .tools import discover_tools, server_prefix


class EnvironmentResourceRegistryPort(Protocol):
    def register(
        self,
        environment_id: str,
        *,
        resource_id: str,
        kind: str,
        close: Callable[[], Any],
    ) -> None: ...


@dataclass
class TaskMCPInstance:
    environment_id: str
    name: str
    config: MCPServerConfig
    client: MCPClient
    tool_prefix: str
    instructions: str = ""


@dataclass
class _TaskScope:
    environment_id: str
    instances: list[TaskMCPInstance] = field(default_factory=list)

    async def close(
        self,
        registry: ToolRegistryPort,
    ) -> None:
        for instance in self.instances:
            registry.unregister_prefix(instance.tool_prefix)
            try:
                await instance.client.close()
            except Exception:
                pass
        self.instances.clear()


class TaskMCPRuntime:
    """Owns task-scoped MCP clients and exposes their tools to one Environment."""

    def __init__(
        self,
        supervisor: Any,
        registry: ToolRegistryPort,
        resources: EnvironmentResourceRegistryPort,
        *,
        sandbox: Optional[Any] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.supervisor = supervisor
        self.registry = registry
        self.resources = resources
        self.sandbox = sandbox
        self.log = log or (lambda _message: None)
        self._scopes: dict[str, _TaskScope] = {}

    async def bind_environment(self, instance: EnvironmentInstance) -> None:
        """Start matching task servers before the query starts."""
        if instance.instance_id in self._scopes:
            return
        raw_contract = instance.metadata.get("environment_contract")
        contract = (
            EnvironmentContract.from_mapping(raw_contract)
            if isinstance(raw_contract, dict) else None
        )
        template = (
            str(contract.metadata.get("template") or "")
            if contract is not None else ""
        )
        features = self._features(instance)
        selected = self.supervisor.task_server_configs(template, tuple(features))
        if not selected:
            return
        scope = _TaskScope(environment_id=instance.instance_id)
        try:
            for name, config in selected:
                if self._active_count(name) >= config.max_instances:
                    raise RuntimeError(
                        f"MCP task server {name} 达到 max_instances="
                        f"{config.max_instances}")
                client = await self._start_client(instance, config)
                tools = await discover_tools(client)
                prefix = server_prefix(name)
                self._assert_tool_namespace(prefix)
                for tool in tools:
                    self.registry.register(
                        tool,
                        ToolDescriptor.from_tool(
                            tool,
                            source=ToolSource.MCP,
                            mcp_server=name,
                        ),
                    )
                scope.instances.append(TaskMCPInstance(
                    environment_id=instance.instance_id,
                    name=name,
                    config=config,
                    client=client,
                    tool_prefix=prefix,
                    instructions=client.instructions,
                ))
        except Exception:
            await scope.close(self.registry)
            raise
        self._scopes[instance.instance_id] = scope
        self.resources.register(
            instance.instance_id,
            resource_id=f"mcp:{instance.instance_id}",
            kind="mcp",
            close=lambda: self._close_scope(instance.instance_id),
        )

    async def _start_client(
        self,
        instance: EnvironmentInstance,
        config: MCPServerConfig,
    ) -> MCPClient:
        transport = None
        if config.command:
            root = Path(instance.workspace_root).resolve()
            if config.workspace_access == "read_only":
                raise RuntimeError(
                    f"MCP task server {config.name} 请求 read_only workspace，"
                    "当前 Sandbox 尚未提供只读任务挂载")
            sandbox = (
                self.sandbox.rebind(root)
                if self.sandbox is not None and hasattr(self.sandbox, "rebind")
                else self.sandbox
            )
            from .stdio_transport import StdioTransport

            transport = StdioTransport(
                config.command,
                config.args,
                config.env,
                cwd=root,
                sandbox=sandbox,
                extra_read_roots=(
                    Path(item).expanduser().resolve()
                    for item in config.allowed_read_roots
                ),
            )
        roots = cast(list[JsonObject], [{
            "uri": Path(instance.workspace_root).as_uri(),
            "name": Path(instance.workspace_root).name,
        }])
        client = MCPClient(
            config,
            transport=transport,
            sampler=getattr(self.supervisor, "_sampler", None),
            roots=roots,
            elicitor=getattr(self.supervisor, "_elicitor", None),
            log=self.log,
            redactor=getattr(self.supervisor, "_redactor", None),
            prompt_surface_registry=getattr(
                self.supervisor, "_prompt_surface_registry", None),
            prompt_surface_executor=getattr(
                self.supervisor, "_prompt_surface_executor", None),
            call_observer=getattr(
                self.supervisor, "_call_observer", None),
        )
        if bool(getattr(
            self.supervisor, "_gateway_execution_required", False
        )):
            client.require_gateway_execution()
        try:
            await client.start()
        except Exception:
            await client.close()
            raise
        return client

    async def _close_scope(self, environment_id: str) -> None:
        scope = self._scopes.pop(environment_id, None)
        if scope is not None:
            await scope.close(self.registry)

    async def close_all(self) -> None:
        for environment_id in tuple(self._scopes):
            await self._close_scope(environment_id)

    def status(self) -> list[dict[str, object]]:
        output: list[dict[str, object]] = []
        for scope in self._scopes.values():
            for instance in scope.instances:
                health = build_mcp_health_snapshot(
                    instance.name,
                    instance.config,
                    instance.client,
                    redactor=getattr(self.supervisor, "_redactor", None),
                )
                output.append({
                    "name": instance.name,
                    "transport": (
                        instance.config.transport
                        or ("sse" if instance.config.url else "stdio")
                    ),
                    "alive": instance.client.alive,
                    "tools": len([
                        name for name in self.registry.names()
                        if name.startswith(instance.tool_prefix)
                    ]),
                    "prompts": 0,
                    "resources": 0,
                    "resource_templates": 0,
                    "oauth": instance.client.oauth is not None,
                    "server": instance.client.server_info.get("name", ""),
                    "instructions": bool(instance.instructions.strip()),
                    "lifecycle": "task",
                    "health_status": MCPHealthStatus(
                        health.aggregate_status).value,
                    "health": health.to_dict(),
                    "protocol_version": (
                        instance.client.server_protocol_version),
                    "source": instance.config.source,
                    "source_path": instance.config.source_path,
                    "owner": instance.config.owner,
                    "plugin": instance.config.plugin_name,
                    "plugin_version": instance.config.plugin_version,
                    "declared_version": instance.config.declared_version,
                    "config_revision": instance.config.config_revision,
                    "secret_references": [
                        {
                            "name": item.name,
                            "reference": item.reference,
                            "delivery": SecretDelivery(item.delivery).value,
                        }
                        for item in instance.config.secret_references
                    ],
                    "egress": {
                        "proxy_configured": bool(
                            instance.config.egress_proxy_url),
                        "required": instance.config.require_egress_proxy,
                        "allowed_domains": list(
                            instance.config.egress_allowed_domains),
                    },
                    "environment_id": instance.environment_id,
                    "environment": instance.config.environment_template,
                })
        return output

    def server_instructions(self) -> list[tuple[str, str]]:
        output: list[tuple[str, str]] = []
        for scope in self._scopes.values():
            for instance in scope.instances:
                if not instance.instructions.strip():
                    continue
                observed = harden_untrusted_text(
                    instance.instructions,
                    redactor=getattr(self.supervisor, "_redactor", None),
                    neutralize_instructions=True,
                    truncation_marker="\n…[MCP task instructions truncated]",
                )
                if observed.text.strip():
                    output.append((instance.name, observed.text.strip()))
        return output

    def _features(self, instance: EnvironmentInstance) -> set[str]:
        values: set[str] = set()
        raw_contract = instance.metadata.get("environment_contract")
        if isinstance(raw_contract, dict):
            metadata = raw_contract.get("metadata")
            if isinstance(metadata, dict):
                template = str(metadata.get("template") or "")
                if template:
                    values.add(template)
                required = metadata.get("required_features")
                if isinstance(required, (list, tuple, set)):
                    values.update(str(item) for item in required)
        values.add(str(instance.kind))
        if instance.capabilities.supports_browser:
            values.add("browser")
        if instance.capabilities.supports_code_execution:
            values.add("code_execution")
        return values

    def _assert_tool_namespace(self, prefix: str) -> None:
        for name in self.registry.names():
            if name.startswith(prefix):
                raise RuntimeError(f"MCP task 工具命名冲突: {name}")

    def _active_count(self, name: str) -> int:
        return sum(
            1
            for scope in self._scopes.values()
            for instance in scope.instances
            if instance.name == name
        )


__all__ = ["TaskMCPInstance", "TaskMCPRuntime"]
