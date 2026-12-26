"""Layered MCP health snapshots and explicit read-only probes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any, Dict, Optional, Sequence, Tuple

from ..contracts.mcp_context import (
    MCPHealthLayer,
    MCPHealthLayerKind,
    MCPHealthSnapshot,
    MCPHealthStatus,
    aggregate_health_status,
)
from ..contracts.tool_catalog_control import ToolRegistryPort
from .client import MCPClient, MCPServerConfig
from .conformance import (
    STATUS_PARTIAL,
    STATUS_SUPPORTED,
    STATUS_UNSUPPORTED,
    STATUS_UNVERIFIED,
    build_conformance_report,
)
from .security import safe_label
from .tools import server_prefix


class MCPHealthMixin:
    clients: Dict[str, MCPClient]
    configs: Dict[str, MCPServerConfig]
    registry: ToolRegistryPort
    _dependency_health: Dict[str, MCPHealthLayer]
    _redactor: Any

    async def run_health_probes(
        self,
        names: Sequence[str] = (),
    ) -> Dict[str, MCPHealthLayer]:
        selected = tuple(names) or tuple(sorted(self.clients))
        for name in selected:
            client = self.clients.get(name)
            cfg = self.configs.get(name)
            if client is None or cfg is None:
                continue
            tools = [
                tool for tool, _descriptor in self.registry.entries()
                if getattr(tool, "name", "").startswith(server_prefix(name))
            ]
            await self._run_health_probe(name, cfg, client, tools)
        return dict(self._dependency_health)

    async def _run_health_probe(
        self,
        name: str,
        cfg: MCPServerConfig,
        client: MCPClient,
        tools: Sequence[object],
    ) -> MCPHealthLayer:
        now = time.time()
        if not cfg.health_probe_tool:
            layer = MCPHealthLayer(
                kind=MCPHealthLayerKind.DEPENDENCY,
                status=MCPHealthStatus.NOT_APPLICABLE,
                detail="未配置业务健康探针",
                observed_at=now,
            )
            self._dependency_health[name] = layer
            return layer
        tool_name = cfg.health_probe_tool
        tool = next((
            item for item in tools
            if str(getattr(item, "remote_name", "") or "") == tool_name
        ), None)
        if tool is None:
            layer = MCPHealthLayer(
                kind=MCPHealthLayerKind.DEPENDENCY,
                status=MCPHealthStatus.DEGRADED,
                detail=f"探针工具不存在: {safe_label(tool_name, max_chars=120)}",
                observed_at=now,
                expires_at=now + cfg.health_probe_ttl_seconds,
                probe_id=tool_name,
            )
            self._dependency_health[name] = layer
            return layer
        if not cfg.health_probe_read_only or not bool(
                getattr(tool, "read_only", False)):
            layer = MCPHealthLayer(
                kind=MCPHealthLayerKind.DEPENDENCY,
                status=MCPHealthStatus.DEGRADED,
                detail=(
                    "拒绝执行健康探针：需要配置与工具声明均为只读"),
                observed_at=now,
                expires_at=now + cfg.health_probe_ttl_seconds,
                probe_id=tool_name,
            )
            self._dependency_health[name] = layer
            return layer
        try:
            token = (
                client.require_gateway_execution()
                if client.gateway_execution_required else "")
            result = await asyncio.wait_for(
                client.call_tool(
                    tool_name,
                    dict(cfg.health_probe_arguments),
                    gateway_token=token,
                ),
                timeout=cfg.health_probe_timeout_seconds,
            )
            healthy = not bool(result.get("isError", False))
            layer = MCPHealthLayer(
                kind=MCPHealthLayerKind.DEPENDENCY,
                status=(
                    MCPHealthStatus.HEALTHY
                    if healthy else MCPHealthStatus.DEGRADED
                ),
                detail=(
                    "只读业务探针通过"
                    if healthy else "只读业务探针返回 isError"
                ),
                observed_at=now,
                expires_at=now + cfg.health_probe_ttl_seconds,
                evidence_digest=_health_digest(result),
                probe_id=tool_name,
            )
        except asyncio.TimeoutError:
            layer = MCPHealthLayer(
                kind=MCPHealthLayerKind.DEPENDENCY,
                status=MCPHealthStatus.DEGRADED,
                detail="只读业务探针超时",
                observed_at=now,
                expires_at=now + cfg.health_probe_ttl_seconds,
                probe_id=tool_name,
            )
        except Exception as exc:
            layer = MCPHealthLayer(
                kind=MCPHealthLayerKind.DEPENDENCY,
                status=MCPHealthStatus.DEGRADED,
                detail=f"只读业务探针失败: {type(exc).__name__}",
                observed_at=now,
                expires_at=now + cfg.health_probe_ttl_seconds,
                probe_id=tool_name,
            )
        self._dependency_health[name] = layer
        return layer

    def health_snapshot(
        self,
        name: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[MCPHealthSnapshot]:
        client = self.clients.get(name)
        cfg = self.configs.get(name)
        if cfg is None:
            return None
        return build_mcp_health_snapshot(
            name,
            cfg,
            client,
            dependency=self._dependency_health.get(name),
            redactor=self._redactor,
            now=now,
        )

    def health_snapshots(self) -> Tuple[MCPHealthSnapshot, ...]:
        return tuple(
            snapshot for name in sorted(self.configs)
            if (snapshot := self.health_snapshot(name)) is not None
        )


def build_mcp_health_snapshot(
    name: str,
    cfg: MCPServerConfig,
    client: Optional[MCPClient],
    *,
    dependency: Optional[MCPHealthLayer] = None,
    redactor: Any = None,
    now: Optional[float] = None,
) -> MCPHealthSnapshot:
    """Build a layered snapshot without executing optional business probes."""
    observed = time.time() if now is None else float(now)
    connected = bool(client is not None and client.alive)
    connection = MCPHealthLayer(
        kind=MCPHealthLayerKind.CONNECTION,
        status=(
            MCPHealthStatus.HEALTHY if connected
            else MCPHealthStatus.UNAVAILABLE
        ),
        detail=(
            "MCP transport connected" if connected
            else (
                "MCP client not started"
                if client is None else "MCP transport disconnected"
            )
        ),
        observed_at=observed,
    )
    protocol = _protocol_health(client, connected, observed, redactor)
    authentication = _authentication_health(client, cfg, observed)
    if dependency is None:
        dependency = MCPHealthLayer(
            kind=MCPHealthLayerKind.DEPENDENCY,
            status=MCPHealthStatus.NOT_APPLICABLE,
            detail="未执行显式业务探针",
            observed_at=observed,
        )
    elif not dependency.is_fresh(observed):
        dependency = MCPHealthLayer(
            kind=MCPHealthLayerKind.DEPENDENCY,
            status=MCPHealthStatus.UNKNOWN,
            detail="业务探针结果已过期",
            observed_at=dependency.observed_at,
            expires_at=dependency.expires_at,
            evidence_digest=dependency.evidence_digest,
            probe_id=dependency.probe_id,
        )
    layers = (connection, protocol, authentication, dependency)
    return MCPHealthSnapshot(
        server=name,
        layers=layers,
        aggregate_status=aggregate_health_status(layers),
        observed_at=observed,
    )


def _protocol_health(
    client: Optional[MCPClient],
    connected: bool,
    observed_at: float,
    redactor: Any,
) -> MCPHealthLayer:
    if client is None or not connected:
        return MCPHealthLayer(
            kind=MCPHealthLayerKind.PROTOCOL,
            status=MCPHealthStatus.UNKNOWN,
            detail="连接不可用，无法验证协议与发现快照",
            observed_at=observed_at,
        )
    try:
        report = build_conformance_report(client, redactor=redactor)
        protocol_check = report.check("protocol:negotiated")
        protocol_status = _health_from_conformance(
            protocol_check.status if protocol_check is not None else "")
        transport = report.check("transport:current")
        if transport is not None and transport.status == STATUS_PARTIAL:
            protocol_status = MCPHealthStatus.DEGRADED
        if not report.discovery_snapshot.is_fresh(observed_at):
            protocol_status = MCPHealthStatus.DEGRADED
        return MCPHealthLayer(
            kind=MCPHealthLayerKind.PROTOCOL,
            status=protocol_status,
            detail="协议与能力发现快照",
            observed_at=report.discovery_snapshot.observed_at,
            expires_at=report.discovery_snapshot.expires_at,
            evidence_digest=report.discovery_snapshot.digest,
        )
    except Exception as exc:
        return MCPHealthLayer(
            kind=MCPHealthLayerKind.PROTOCOL,
            status=MCPHealthStatus.UNKNOWN,
            detail=f"协议健康不可确定: {type(exc).__name__}",
            observed_at=observed_at,
        )


def _health_digest(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _health_from_conformance(status: str) -> MCPHealthStatus:
    return {
        STATUS_SUPPORTED: MCPHealthStatus.HEALTHY,
        STATUS_PARTIAL: MCPHealthStatus.DEGRADED,
        STATUS_UNSUPPORTED: MCPHealthStatus.UNAVAILABLE,
        STATUS_UNVERIFIED: MCPHealthStatus.UNAVAILABLE,
    }.get(status, MCPHealthStatus.UNKNOWN)


def _authentication_health(
    client: Optional[MCPClient],
    cfg: MCPServerConfig,
    observed_at: float,
) -> MCPHealthLayer:
    oauth = getattr(client, "oauth", None) if client is not None else None
    if oauth is not None:
        has_token = bool(getattr(oauth, "has_token", False))
        if not has_token:
            status = MCPHealthStatus.UNAVAILABLE
            detail = "OAuth token missing"
        else:
            try:
                access_token = str(
                    getattr(oauth, "access_token", "") or "")
            except Exception:
                access_token = ""
            if not access_token:
                status = MCPHealthStatus.DEGRADED
                detail = "OAuth token unavailable or expired"
            elif client is None or not client.alive:
                status = MCPHealthStatus.UNKNOWN
                detail = "OAuth token available; endpoint disconnected"
            else:
                status = MCPHealthStatus.HEALTHY
                detail = "OAuth credential available at connected endpoint"
        return MCPHealthLayer(
            kind=MCPHealthLayerKind.AUTHENTICATION,
            status=status,
            detail=detail,
            observed_at=observed_at,
        )
    header_names = {str(name).lower() for name in cfg.headers}
    if header_names & {"authorization", "proxy-authorization"}:
        return MCPHealthLayer(
            kind=MCPHealthLayerKind.AUTHENTICATION,
            status=(
                MCPHealthStatus.HEALTHY
                if client is not None and client.alive
                else MCPHealthStatus.UNKNOWN
            ),
            detail=(
                "static authentication header accepted by connected endpoint"
                if client is not None and client.alive
                else "static authentication header configured; endpoint disconnected"
            ),
            observed_at=observed_at,
        )
    return MCPHealthLayer(
        kind=MCPHealthLayerKind.AUTHENTICATION,
        status=MCPHealthStatus.NOT_APPLICABLE,
        detail="no caller-visible MCP authentication requirement",
        observed_at=observed_at,
    )


__all__ = ["MCPHealthMixin", "build_mcp_health_snapshot"]
