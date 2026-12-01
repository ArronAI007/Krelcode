"""MCPSupervisor：MCP 服务器集群的热重载管理。

职责：
- sync(servers_config)：配置 diff——新增的启动、删除的停止并注销工具、
  变更的（command/args/env/url/headers/timeout）先停后启
- check_and_restart()：把已断开（进程崩溃/SSE 断流）的服务器重启并重注册工具
- status()：给 REPL /mcp 展示
- close_all()：退出时优雅关闭

工具注册/注销都走 ToolRegistry（unregister_prefix 按 <server>__ 前缀清理），
AgentLoop 无需感知服务器的来去。单服务器失败只告警，不阻断其他服务器。
"""

from __future__ import annotations

import asyncio
import os
import re
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..contracts.prompt_surface import (
    MCP_INSTRUCTIONS_SURFACE_CONTRACT,
    PromptSurfaceExecutorPort,
)
from ..contracts.json import JsonObject
from ..contracts.mcp_context import (
    MCPHealthLayer,
    MCPHealthStatus,
)
from ..contracts.tool import ToolDescriptor, ToolSource
from ..tools.registry import ToolRegistry
from .client import MCPClient, MCPServerConfig
from .conformance import (
    MCPConformanceReport,
    build_conformance_report,
    format_conformance_report,
)
from .health import MCPHealthMixin, build_mcp_health_snapshot
from .security import harden_untrusted_text, safe_label
from .tools import discover_tools, sanitize, server_prefix


_ENV_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_VARIABLE.sub(
            lambda match: os.environ.get(match.group(1), ""), value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_expand_env(item) for item in value)
    if isinstance(value, dict):
        return {str(key): _expand_env(item) for key, item in value.items()}
    return value


def config_from_spec(name: str, spec: Any) -> Optional[MCPServerConfig]:
    """TOML [mcp_servers.<name>] → MCPServerConfig；非法配置返回 None。"""
    if not isinstance(spec, dict):
        return None
    command = spec.get("command")
    url = spec.get("url")
    if not command and not url:
        return None
    runtime = spec.get("runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    required_features = (
        runtime.get("required_features")
        or spec.get("required_features")
        or ()
    )
    if isinstance(required_features, str):
        required_features = (required_features,)
    elif not isinstance(required_features, (list, tuple, set)):
        required_features = ()
    allowed_read_roots = (
        runtime.get("allowed_read_roots")
        or spec.get("allowed_read_roots")
        or ()
    )
    if isinstance(allowed_read_roots, str):
        allowed_read_roots = (allowed_read_roots,)
    elif not isinstance(allowed_read_roots, (list, tuple, set)):
        allowed_read_roots = ()
    health_probe = spec.get("health_probe")
    health_probe = health_probe if isinstance(health_probe, dict) else {}
    probe_tool = (
        spec.get("health_probe_tool")
        or runtime.get("health_probe_tool")
        or health_probe.get("tool")
        or ""
    )
    probe_arguments = health_probe.get(
        "arguments", spec.get("health_probe_arguments", {}))
    probe_arguments = (
        dict(probe_arguments)
        if isinstance(probe_arguments, dict) else {}
    )
    source = str(
        spec.get("_source")
        or ("plugin" if spec.get("_plugin") else "project_config")
    ).strip()
    return MCPServerConfig(
        name=name,
        command=str(command) if command else None,
        args=[str(a) for a in spec.get("args", [])],
        env=dict(spec.get("env") or {}),
        url=str(url) if url else None,
        headers=dict(_expand_env(spec.get("headers") or {})),
        oauth=dict(_expand_env(spec.get("oauth") or {})),
        transport=spec.get("transport"),
        listener_retries=int(spec.get("listener_retries", 3)),
        listener_retry_delay=float(spec.get("listener_retry_delay", 1.0)),
        timeout=float(spec.get("timeout", 30.0)),
        lifecycle=str(
            spec.get("lifecycle") or runtime.get("lifecycle") or "global"),
        environment_template=str(
            spec.get("environment")
            or runtime.get("environment")
            or runtime.get("environment_template")
            or ""
        ),
        idle_ttl_seconds=float(
            spec.get("idle_ttl_seconds")
            or runtime.get("idle_ttl_seconds")
            or 300.0
        ),
        max_instances=int(
            spec.get("max_instances")
            or runtime.get("max_instances")
            or 1
        ),
        required_features=tuple(str(item) for item in required_features),
        workspace_access=str(
            runtime.get("workspace_access")
            or spec.get("workspace_access")
            or "read_write"
        ),
        allowed_read_roots=tuple(
            str(item) for item in allowed_read_roots),
        health_probe_tool=str(probe_tool),
        health_probe_arguments=probe_arguments,
        health_probe_ttl_seconds=float(
            health_probe.get(
                "ttl_seconds",
                spec.get("health_probe_ttl_seconds", 300.0),
            )
        ),
        health_probe_timeout_seconds=float(
            health_probe.get(
                "timeout_seconds",
                spec.get("health_probe_timeout_seconds", 15.0),
            )
        ),
        source=source,
        source_path=str(spec.get("_source_path") or ""),
        owner=str(
            spec.get("owner")
            or spec.get("_plugin")
            or ("user" if source == "project_config" else "")),
        plugin_name=str(spec.get("_plugin") or ""),
        plugin_version=str(spec.get("_plugin_version") or ""),
        declared_version=str(
            spec.get("version")
            or spec.get("_plugin_version")
            or "1"),
        config_revision=str(spec.get("_config_revision") or ""),
    )


class MCPSupervisor(MCPHealthMixin):
    def __init__(
        self,
        registry: ToolRegistry,
        log: Callable[[str], None] = print,
        sampler: Optional[Any] = None,
        roots: Optional[List[Dict[str, Any]]] = None,
        elicitor: Optional[Any] = None,
        redactor: Optional[Any] = None,
        prompt_surface_registry: Optional[Any] = None,
        prompt_surface_executor: Optional[PromptSurfaceExecutorPort] = None,
    ) -> None:
        self.registry = registry
        self._log = log
        self._sampler = sampler      # 服务器 sampling 请求的回调（app 注入）
        self._roots = list(roots or [])
        self._elicitor = elicitor
        self._redactor = redactor
        self._prompt_surface_registry = prompt_surface_registry
        self._prompt_surface_executor = prompt_surface_executor
        self.clients: Dict[str, MCPClient] = {}
        self.configs: Dict[str, MCPServerConfig] = {}
        self.task_configs: Dict[str, MCPServerConfig] = {}
        self.task_runtime: Optional[Any] = None
        self.prompts: Dict[str, tuple[JsonObject, ...]] = {}
        self.resources: Dict[str, tuple[JsonObject, ...]] = {}
        self.resource_templates: Dict[str, tuple[JsonObject, ...]] = {}
        self.on_prompts_changed: Optional[Callable[[], Any]] = None
        self._refresh_locks: Dict[str, asyncio.Lock] = {}
        self._gateway_execution_required = False
        self._dependency_health: Dict[str, MCPHealthLayer] = {}

    def require_gateway_execution(self) -> Dict[str, str]:
        """Make managed MCP clients reject direct tools/call execution."""
        self._gateway_execution_required = True
        return {
            name: client.require_gateway_execution()
            for name, client in self.clients.items()
        }

    def gateway_execution_token(self, name: str) -> str:
        if not self._gateway_execution_required:
            return ""
        client = self.clients.get(name)
        if client is None or not client.gateway_execution_required:
            return ""
        return client.require_gateway_execution()

    # -- 配置同步 -------------------------------------------------------------------

    async def sync(self, servers: Optional[Dict[str, Any]]) -> None:
        desired: Dict[str, MCPServerConfig] = {}
        task_desired: Dict[str, MCPServerConfig] = {}
        for name, spec in (servers or {}).items():
            cfg = config_from_spec(name, spec)
            if cfg is None:
                self._log(f"[mcp] 跳过 {name}: 配置需要 command 或 url")
                continue
            if cfg.lifecycle == "task":
                task_desired[name] = cfg
            else:
                desired[name] = cfg

        # 删除的服务器
        for name in list(self.configs):
            if name not in desired:
                await self._stop(name)
                self._log(f"[mcp] {name} 已停止（配置移除）")
        self.task_configs = task_desired

        # 新增/变更的服务器
        for name, cfg in desired.items():
            if name in self.clients and self.configs.get(name) == cfg:
                continue  # 配置未变，保持连接
            if name in self.clients:
                await self._stop(name)
                self._log(f"[mcp] {name} 配置变更，重启中…")
            await self._start(name, cfg)

    def attach_task_runtime(self, runtime: object) -> None:
        self.task_runtime = runtime

    def rebind_roots(self, workspace_root: Any) -> None:
        root = Path(workspace_root).resolve()
        self._roots = [{"uri": root.as_uri(), "name": root.name}]
        for client in self.clients.values():
            client.set_roots(self._roots)

    def task_server_configs(
        self,
        environment_template: str = "",
        available_features: Sequence[str] = (),
    ) -> tuple[tuple[str, MCPServerConfig], ...]:
        template = str(environment_template or "").strip().lower()
        features = {str(item) for item in available_features}
        selected: list[tuple[str, MCPServerConfig]] = []
        for name, cfg in sorted(self.task_configs.items()):
            if cfg.environment_template and cfg.environment_template != template:
                continue
            missing = sorted(set(cfg.required_features) - features)
            if missing:
                self._log(
                    f"[mcp] task server {name} 缺少 Environment features: "
                    + ", ".join(missing))
                continue
            selected.append((name, cfg))
        return tuple(selected)

    async def _start(self, name: str, cfg: MCPServerConfig) -> bool:
        self.configs[name] = cfg
        client = MCPClient(
            cfg,
            sampler=self._sampler,
            roots=self._roots,
            elicitor=self._elicitor,
            on_notification=partial(self._handle_notification, name),
            log=self._log,
            redactor=self._redactor,
            prompt_surface_registry=self._prompt_surface_registry,
            prompt_surface_executor=self._prompt_surface_executor,
        )
        if self._gateway_execution_required:
            client.require_gateway_execution()
        try:
            await client.start()
            tools = await discover_tools(client)
            prompts = await self._load_prompts(name, client)
            resources = await self._load_resources(name, client)
            templates = await self._load_resource_templates(name, client)
            await self._run_health_probe(name, cfg, client, tools)
        except Exception as e:
            self._log(f"[mcp] 服务器 {name} 启动失败，已跳过: {type(e).__name__}: {e}")
            await client.close()
            return False
        self.clients[name] = client
        self.prompts[name] = prompts
        self.resources[name] = resources
        self.resource_templates[name] = templates
        for tool in tools:
            self.registry.register(
                tool,
                ToolDescriptor.from_tool(
                    tool, source=ToolSource.MCP, mcp_server=name),
            )
        transport_kind = getattr(client._transport, "kind", "?")
        info = client.server_info.get("name", name)
        self._log(f"[mcp] {name}（{info}，{transport_kind}）已连接，{len(tools)} 个远程工具")
        return True

    async def _stop(self, name: str) -> int:
        client = self.clients.pop(name, None)
        self.configs.pop(name, None)
        self.prompts.pop(name, None)
        self.resources.pop(name, None)
        self.resource_templates.pop(name, None)
        self._refresh_locks.pop(name, None)
        self._dependency_health.pop(name, None)
        removed = self.registry.unregister_prefix(server_prefix(name))
        if client is not None:
            await client.close()
        return removed

    # -- 热重启 ---------------------------------------------------------------------

    async def check_and_restart(self) -> List[str]:
        """把已断开的服务器重启并重注册工具；返回成功重启的名字列表。"""
        restarted: List[str] = []
        for name, client in list(self.clients.items()):
            if client.alive:
                continue
            cfg = self.configs.get(name)
            self.registry.unregister_prefix(server_prefix(name))
            self.clients.pop(name, None)
            await client.close()
            if cfg is not None and await self._start(name, cfg):
                restarted.append(name)
        return restarted

    async def refresh_prompts(self) -> None:
        """配置未变时也重新拉取 prompts/list（供 /mcp reload）。"""
        for name, client in list(self.clients.items()):
            if client.alive:
                self.prompts[name] = await self._load_prompts(name, client)
        await self._notify_prompts_changed()

    async def refresh_metadata(self, name: str, kind: Optional[str] = None) -> None:
        """Refresh one server after list_changed or /mcp reload.

        kind is one of tools/resources/prompts; None refreshes every discoverable
        category. Tool replacement is validated before registry mutation.
        """
        client = self.clients.get(name)
        if client is None or not client.alive:
            return
        lock = self._refresh_locks.setdefault(name, asyncio.Lock())
        async with lock:
            if kind in (None, "tools") and client.supports("tools"):
                tools = await discover_tools(client)
                self._replace_server_tools(name, tools)
            if kind in (None, "resources") and client.supports("resources"):
                self.resources[name] = await self._load_resources(name, client)
                self.resource_templates[name] = (
                    await self._load_resource_templates(name, client))
            if kind in (None, "prompts") and client.supports("prompts"):
                self.prompts[name] = await self._load_prompts(name, client)
                await self._notify_prompts_changed()

    def _replace_server_tools(self, name: str, tools: list[Any]) -> None:
        names = [str(tool.name) for tool in tools]
        if len(names) != len(set(names)):
            raise ValueError(f"MCP 服务器 {name!r} 返回了重复工具名")
        prefix = server_prefix(name)
        conflicting = [
            tool_name for tool_name in names
            if not tool_name.startswith(prefix)
            or (self.registry.get(tool_name) is not None
                and not tool_name.startswith(prefix))
        ]
        if conflicting:
            raise ValueError(
                f"MCP 服务器 {name!r} 工具命名冲突: {', '.join(conflicting)}")
        self.registry.unregister_prefix(prefix)
        for tool in tools:
            self.registry.register(
                tool,
                ToolDescriptor.from_tool(
                    tool, source=ToolSource.MCP, mcp_server=name),
            )
        self._log(f"[mcp] {name} 工具列表已刷新：{len(tools)} 个")

    async def _handle_notification(
        self, name: str, method: str, _params: Dict[str, Any],
    ) -> None:
        kind = {
            "notifications/tools/list_changed": "tools",
            "notifications/resources/list_changed": "resources",
            "notifications/prompts/list_changed": "prompts",
        }.get(method)
        if kind is None:
            return
        try:
            await self.refresh_metadata(name, kind)
        except Exception as exc:
            self._log(
                f"[mcp] {name} {kind}/list_changed 刷新失败: "
                f"{type(exc).__name__}: {exc}")

    async def _notify_prompts_changed(self) -> None:
        if self.on_prompts_changed is None:
            return
        try:
            pending = self.on_prompts_changed()
            if asyncio.iscoroutine(pending):
                await pending
        except Exception as exc:
            self._log(
                f"[mcp] Prompt 命令刷新失败: {type(exc).__name__}: {exc}")

    async def authorize(self, name: str) -> None:
        """Run the interactive OAuth flow and restart the server if needed."""
        cfg = self.configs.get(name)
        if cfg is None:
            raise KeyError(f"未知 MCP 服务器: {name}")
        if cfg.oauth == {}:
            raise ValueError(f"MCP 服务器 {name!r} 未配置 OAuth")
        existing = self.clients.get(name)
        client = existing or MCPClient(
            cfg,
            sampler=self._sampler,
            roots=self._roots,
            elicitor=self._elicitor,
            log=self._log,
            redactor=self._redactor,
            prompt_surface_registry=self._prompt_surface_registry,
            prompt_surface_executor=self._prompt_surface_executor,
        )
        if client.oauth is None:
            raise ValueError(f"MCP 服务器 {name!r} 的 OAuth 配置不可用")
        await client.oauth.authorize_interactive()
        if existing is not None:
            await self._stop(name)
            self.configs[name] = cfg
            if not await self._start(name, cfg):
                raise RuntimeError(f"MCP 服务器 {name!r} OAuth 后重启失败")
        elif not await self._start(name, cfg):
            raise RuntimeError(f"MCP 服务器 {name!r} OAuth 后启动失败")

    async def _load_prompts(
        self, name: str, client: MCPClient,
    ) -> tuple[JsonObject, ...]:
        if not client.supports("prompts"):
            return ()
        try:
            return tuple(await client.list_prompts())
        except Exception as exc:
            self._log(
                f"[mcp] {name} prompts/list 失败，继续使用其他能力: "
                f"{type(exc).__name__}: {exc}")
            return ()

    async def _load_resources(
        self, name: str, client: MCPClient,
    ) -> tuple[JsonObject, ...]:
        if not client.supports("resources"):
            return ()
        try:
            return tuple(await client.list_resources())
        except Exception as exc:
            self._log(
                f"[mcp] {name} resources/list 失败，继续使用其他能力: "
                f"{type(exc).__name__}: {exc}")
            return ()

    async def _load_resource_templates(
        self, name: str, client: MCPClient,
    ) -> tuple[JsonObject, ...]:
        if not client.supports("resources"):
            return ()
        try:
            return tuple(await client.list_resource_templates())
        except Exception as exc:
            self._log(
                f"[mcp] {name} resources/templates/list 失败，"
                f"继续使用其他能力: {type(exc).__name__}: {exc}")
            return ()

    def prompt_records(self) -> List[Dict[str, Any]]:
        """命令层可消费的 Prompt 元数据快照。"""
        records: List[Dict[str, Any]] = []
        for server, prompts in self.prompts.items():
            for prompt in prompts:
                remote_name = safe_label(
                    prompt.get("name", ""), max_chars=200,
                    redactor=self._redactor)
                if not remote_name:
                    continue
                raw_arguments = prompt.get("arguments")
                arguments = raw_arguments if isinstance(raw_arguments, list) else []
                argument_names = tuple(
                    safe_label(
                        item.get("name"), max_chars=120,
                        redactor=self._redactor)
                    for item in arguments
                    if isinstance(item, dict) and item.get("name")
                )
                description = harden_untrusted_text(
                    prompt.get("description") or "",
                    redactor=self._redactor,
                    neutralize_instructions=True,
                    truncation_marker=(
                        "…[untrusted MCP prompt metadata truncated]"),
                ).text
                records.append({
                    "command_name": f"mcp__{sanitize(server)}__{sanitize(remote_name)}",
                    "server": server,
                    "prompt_name": remote_name,
                    "description": description,
                    "argument_names": argument_names,
                })
        return records

    async def get_prompt(
        self, server: str, name: str, arguments: JsonObject,
    ) -> JsonObject:
        client = self.clients.get(server)
        if client is None:
            raise RuntimeError(f"MCP 服务器 {server!r} 未连接")
        return await client.get_prompt(name, arguments)

    # -- 观测 -----------------------------------------------------------------------

    def status(self) -> List[Dict[str, Any]]:
        out: list[Dict[str, Any]] = []
        seen: set[str] = set()
        for name, cfg in self.configs.items():
            seen.add(name)
            client = self.clients.get(name)
            prefix = server_prefix(name)
            tool_count = len([n for n in self.registry.names() if n.startswith(prefix)])
            transport_name = (
                getattr(client._transport, "kind", "?")
                if client is not None else
                (cfg.transport or ("sse" if cfg.url else "stdio"))
            )
            health = self.health_snapshot(name)
            out.append({
                "name": name,
                "transport": transport_name,
                "alive": bool(client is not None and client.alive),
                "tools": tool_count,
                "prompts": len(self.prompts.get(name, ())),
                "resources": len(self.resources.get(name, ())),
                "resource_templates": len(self.resource_templates.get(name, ())),
                "oauth": bool(
                    client is not None and client.oauth is not None),
                "server": (
                    client.server_info.get("name", "")
                    if client is not None else ""),
                "instructions": bool(
                    client is not None and client.instructions.strip()),
                "lifecycle": "global",
                "health_status": (
                    MCPHealthStatus(health.aggregate_status).value
                    if health is not None else "unknown"),
                "health": health.to_dict() if health is not None else {},
                "protocol_version": (
                    client.server_protocol_version
                    if client is not None else ""),
                "source": cfg.source,
                "source_path": cfg.source_path,
                "owner": cfg.owner,
                "plugin": cfg.plugin_name,
                "plugin_version": cfg.plugin_version,
                "declared_version": cfg.declared_version,
                "config_revision": cfg.config_revision,
            })
        if self.task_runtime is not None:
            status = getattr(self.task_runtime, "status", None)
            if callable(status):
                for item in status():
                    name = str(item.get("name") or "")
                    if name and name not in seen:
                        out.append(dict(item))
                        seen.add(name)
        for name, cfg in sorted(self.task_configs.items()):
            if name in seen:
                continue
            health = build_mcp_health_snapshot(
                name,
                cfg,
                None,
                redactor=self._redactor,
            )
            out.append({
                "name": name,
                "transport": cfg.transport or (
                    "sse" if cfg.url else "stdio"),
                "alive": False,
                "tools": 0,
                "prompts": 0,
                "resources": 0,
                "resource_templates": 0,
                "oauth": bool(cfg.oauth),
                "server": "",
                "instructions": False,
                "lifecycle": "task",
                "environment": cfg.environment_template,
                "health_status": MCPHealthStatus(
                    health.aggregate_status).value,
                "health": health.to_dict(),
                "protocol_version": "",
                "source": cfg.source,
                "source_path": cfg.source_path,
                "owner": cfg.owner,
                "plugin": cfg.plugin_name,
                "plugin_version": cfg.plugin_version,
                "declared_version": cfg.declared_version,
                "config_revision": cfg.config_revision,
            })
        return out

    def conformance_reports(
        self,
        server: str = "",
    ) -> List[MCPConformanceReport]:
        """Return safe, content-light protocol reports for connected servers."""
        if server and server not in self.clients:
            raise KeyError(f"未知 MCP 服务器: {server}")
        names = [server] if server else sorted(self.clients)
        reports: list[MCPConformanceReport] = []
        for name in names:
            client = self.clients[name]
            prefix = server_prefix(name)
            reports.append(build_conformance_report(
                client,
                loaded_tools=len([
                    item for item in self.registry.names()
                    if item.startswith(prefix)
                ]),
                loaded_prompts=len(self.prompts.get(name, ())),
                loaded_resources=len(self.resources.get(name, ())),
                loaded_resource_templates=len(
                    self.resource_templates.get(name, ())),
                redactor=self._redactor,
            ))
        return reports

    def conformance_lines(self, server: str = "") -> List[str]:
        lines: list[str] = []
        for report in self.conformance_reports(server):
            if lines:
                lines.append("")
            lines.extend(format_conformance_report(report))
        return lines

    def server_instructions(self) -> tuple[tuple[str, str], ...]:
        """Return connected server guidance without exposing it in status logs."""
        entries = []
        for name, client in self.clients.items():
            if not client.alive:
                continue
            text = str(client.instructions or "").strip()
            if text:
                clean = harden_untrusted_text(
                    text,
                    max_chars=MCP_INSTRUCTIONS_SURFACE_CONTRACT.max_output_chars,
                    redactor=self._redactor,
                    neutralize_instructions=True,
                    truncation_marker="\n…[MCP instructions truncated]",
                ).text.strip()
                if clean:
                    entries.append((name, clean))
        if self.task_runtime is not None:
            task_entries = getattr(self.task_runtime, "server_instructions", None)
            if callable(task_entries):
                entries.extend(task_entries())
        return tuple(sorted(entries))

    async def close_all(self) -> None:
        if self.task_runtime is not None:
            close_task = getattr(self.task_runtime, "close_all", None)
            if callable(close_task):
                await close_task()
        for name in list(self.clients):
            client = self.clients.pop(name, None)
            self.configs.pop(name, None)
            self.prompts.pop(name, None)
            self.resources.pop(name, None)
            self.resource_templates.pop(name, None)
            self._refresh_locks.pop(name, None)
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass
