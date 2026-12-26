"""MCPSupervisor 测试：配置 diff 同步、工具注册/注销、崩溃热重启。"""

import asyncio
import sys
from pathlib import Path

import pytest

from krelcode.execution.mcp.supervisor import MCPSupervisor, config_from_spec
from krelcode.execution.mcp.tools import server_prefix
from krelcode.contracts.mcp_context import (
    MCPHealthLayerKind,
    MCPHealthStatus,
)
from krelcode.contracts.tool import ToolSource
from krelcode.execution.tools.registry import ToolRegistry

STUB = Path(__file__).parent / "mcp_stub_server.py"
STUB_SPEC = {"command": sys.executable, "args": [str(STUB)], "timeout": 15.0}


def run(coro):
    return asyncio.run(coro)


def make_sup():
    registry = ToolRegistry()
    logs = []
    sup = MCPSupervisor(registry, log=logs.append)
    return sup, registry, logs


# -- config_from_spec --------------------------------------------------------------------

def test_config_from_spec_stdio_and_url_and_invalid():
    cfg = config_from_spec("a", {"command": "x", "args": ["1"]})
    assert cfg.command == "x" and cfg.args == ["1"] and cfg.url is None
    cfg2 = config_from_spec("b", {"url": "http://h/sse", "headers": {"K": "V"}})
    assert cfg2.url == "http://h/sse" and cfg2.headers == {"K": "V"}
    cfg3 = config_from_spec("p", {
        "command": "x",
        "_plugin": "demo",
        "_plugin_version": "1.2",
        "_source": "plugin:demo@1.2",
        "owner": "owner-a",
        "health_probe": {
            "tool": "ping",
            "read_only": True,
            "ttl_seconds": 20,
        },
    })
    assert cfg3 is not None
    assert cfg3.source == "plugin:demo@1.2"
    assert cfg3.owner == "owner-a"
    assert cfg3.declared_version == "1.2"
    assert cfg3.health_probe_tool == "ping"
    assert cfg3.health_probe_read_only is True
    assert cfg3.health_probe_ttl_seconds == 20
    assert config_from_spec("c", {}) is None
    assert config_from_spec("d", "not a dict") is None


# -- sync：增 / 删 / 改 ---------------------------------------------------------------------

def test_sync_add_registers_tools_and_status():
    async def go():
        sup, registry, logs = make_sup()
        await sup.sync({"stub": STUB_SPEC})
        try:
            names = registry.names()
            # 7 个远程工具（含 4 个反向探测）+ 5 个能力工具
            # （resources/templates/prompts）
            assert len(names) == 13 and all(n.startswith("stub__") for n in names)
            assert all(
                registry.descriptor(name).source is ToolSource.MCP
                and registry.descriptor(name).mcp_server == "stub"
                for name in names
            )
            status = sup.status()[0]
            assert status["alive"] and status["transport"] == "stdio"
            assert status["tools"] == 13 and status["server"] == "stub-server"
            assert any("已连接" in l for l in logs)
        finally:
            await sup.close_all()
    run(go())


def test_health_snapshot_layers_and_explicit_read_only_probe():
    async def go():
        sup, _registry, _logs = make_sup()
        spec = dict(
            STUB_SPEC,
            owner="platform",
            version="2.1",
            health_probe={
                "tool": "probe_ping",
                "read_only": True,
                "ttl_seconds": 30,
                "timeout_seconds": 5,
            },
        )
        await sup.sync({"stub": spec})
        try:
            snapshot = sup.health_snapshot("stub")
            assert snapshot is not None
            assert snapshot.layer(
                MCPHealthLayerKind.CONNECTION).status is (
                    MCPHealthStatus.HEALTHY)
            assert snapshot.layer(
                MCPHealthLayerKind.PROTOCOL).status is (
                    MCPHealthStatus.HEALTHY)
            assert snapshot.layer(
                MCPHealthLayerKind.AUTHENTICATION).status is (
                    MCPHealthStatus.NOT_APPLICABLE)
            dependency = snapshot.layer(MCPHealthLayerKind.DEPENDENCY)
            assert dependency.status is MCPHealthStatus.HEALTHY
            assert dependency.evidence_digest
            status = sup.status()[0]
            assert status["health_status"] == "healthy"
            assert status["source"] == "project_config"
            assert status["owner"] == "platform"
            assert status["declared_version"] == "2.1"
        finally:
            await sup.close_all()
    run(go())


def test_health_probe_refuses_non_read_only_tool():
    async def go():
        sup, _registry, _logs = make_sup()
        await sup.sync({
            "stub": dict(STUB_SPEC, health_probe_tool="echo"),
        })
        try:
            snapshot = sup.health_snapshot("stub")
            assert snapshot is not None
            dependency = snapshot.layer(MCPHealthLayerKind.DEPENDENCY)
            assert dependency.status is MCPHealthStatus.DEGRADED
            assert "均为只读" in dependency.detail
            assert snapshot.aggregate_status is MCPHealthStatus.DEGRADED
        finally:
            await sup.close_all()
    run(go())


def test_health_probe_rejects_untrusted_remote_read_only_hint():
    async def go():
        sup, _registry, _logs = make_sup()
        await sup.sync({
            "stub": dict(STUB_SPEC, health_probe_tool="probe_ping"),
        })
        try:
            snapshot = sup.health_snapshot("stub")
            assert snapshot is not None
            dependency = snapshot.layer(MCPHealthLayerKind.DEPENDENCY)
            assert dependency.status is MCPHealthStatus.DEGRADED
            assert "均为只读" in dependency.detail
        finally:
            await sup.close_all()
    run(go())


def test_unstarted_server_reports_unavailable_connection_layer():
    sup, _registry, _logs = make_sup()
    cfg = config_from_spec("offline", {"command": "missing-server"})
    assert cfg is not None
    sup.configs[cfg.name] = cfg

    snapshot = sup.health_snapshot("offline")
    assert snapshot is not None
    assert snapshot.aggregate_status is MCPHealthStatus.UNAVAILABLE
    assert snapshot.layer(
        MCPHealthLayerKind.CONNECTION).status is (
            MCPHealthStatus.UNAVAILABLE)
    assert snapshot.layer(
        MCPHealthLayerKind.PROTOCOL).status is MCPHealthStatus.UNKNOWN
    assert snapshot.layer(
        MCPHealthLayerKind.DEPENDENCY).status is (
            MCPHealthStatus.NOT_APPLICABLE)
    status = sup.status()[0]
    assert status["health_status"] == "unavailable"
    assert status["health"]["layers"]


def test_sync_idempotent_same_config_keeps_client():
    async def go():
        sup, registry, _ = make_sup()
        await sup.sync({"stub": STUB_SPEC})
        client1 = sup.clients["stub"]
        await sup.sync({"stub": dict(STUB_SPEC)})  # 相同配置
        assert sup.clients["stub"] is client1      # 未重启
        await sup.close_all()
    run(go())


def test_enterprise_mode_requires_gateway_for_managed_clients():
    async def go():
        sup, _registry, _ = make_sup()
        await sup.sync({"stub": STUB_SPEC})
        try:
            tokens = sup.require_gateway_execution()
            client = sup.clients["stub"]
            assert client.gateway_execution_required
            with pytest.raises(Exception, match="MCPGateway"):
                await client.call_tool("echo", {"text": "direct"})
            allowed = await client.call_tool(
                "echo",
                {"text": "gateway"},
                gateway_token=tokens["stub"],
            )
            assert allowed["content"][0]["text"] == "gateway"
        finally:
            await sup.close_all()
    run(go())


def test_sync_remove_unregisters_tools_and_closes():
    async def go():
        sup, registry, logs = make_sup()
        await sup.sync({"stub": STUB_SPEC})
        client = sup.clients["stub"]
        await sup.sync({})                          # 配置移除
        assert registry.names() == []
        assert registry.descriptor("stub__echo") is None
        assert not client.alive
        assert sup.clients == {}
        assert any("已停止" in l for l in logs)
    run(go())


def test_sync_changed_config_restarts():
    async def go():
        sup, registry, _ = make_sup()
        await sup.sync({"stub": STUB_SPEC})
        client1 = sup.clients["stub"]
        changed = dict(STUB_SPEC, timeout=12.0)     # 配置变更
        await sup.sync({"stub": changed})
        client2 = sup.clients["stub"]
        assert client2 is not client1
        assert not client1.alive and client2.alive
        assert len([n for n in registry.names() if n.startswith("stub__")]) == 13
        await sup.close_all()
    run(go())


def test_sync_skips_invalid_and_broken_servers():
    async def go():
        sup, registry, logs = make_sup()
        await sup.sync({
            "invalid": {},
            "broken": {"command": "/nonexistent/mcp-server"},
        })
        assert registry.names() == []
        assert sup.clients == {}
        assert any("跳过 invalid" in l for l in logs)
        assert any("broken 启动失败" in l for l in logs)
    run(go())


# -- 崩溃热重启 -------------------------------------------------------------------------------

def test_check_and_restart_recovers_crashed_server():
    async def go():
        sup, registry, _ = make_sup()
        await sup.sync({"stub": STUB_SPEC})
        client = sup.clients["stub"]
        client._transport._proc.kill()      # 模拟崩溃
        await asyncio.sleep(0.3)
        assert not client.alive

        restarted = await sup.check_and_restart()
        assert restarted == ["stub"]
        new_client = sup.clients["stub"]
        assert new_client is not client and new_client.alive
        # 工具重注册且可调用
        assert len(registry.names()) == 13
        echo = registry.get("stub__echo")
        from krelcode.execution.safety.tool_context import ToolContext
        assert registry.descriptor("stub__echo").mcp_server == "stub"
        result = await echo.execute({"text": "复活"}, ToolContext(workspace_root=Path(".")))
        assert result.content == "复活"
        await sup.close_all()
    run(go())


def test_check_and_restart_noop_when_healthy():
    async def go():
        sup, _, _ = make_sup()
        await sup.sync({"stub": STUB_SPEC})
        assert await sup.check_and_restart() == []
        await sup.close_all()
    run(go())


# -- registry 前缀注销 ---------------------------------------------------------------------------

def test_registry_unregister_and_prefix():
    from krelcode.execution.mcp.tools import MCPTool

    class DummyClient:
        name = "srv"
    t1 = MCPTool(DummyClient(), {"name": "a"})
    t2 = MCPTool(DummyClient(), {"name": "b"})

    class Local:
        name = "local"
        description = ""
        parameters = {}
    registry = ToolRegistry([t1, t2, Local()])
    assert server_prefix("srv") == "srv__"
    assert registry.unregister_prefix("srv__") == 2
    assert registry.names() == ["local"]
    assert registry.unregister("local") is True
    assert registry.unregister("ghost") is False
    assert registry.names() == []


def test_mcp_tool_honors_read_only_annotation():
    from krelcode.execution.mcp.tools import MCPTool

    class DummyClient:
        name = "srv"

    readonly = MCPTool(DummyClient(), {
        "name": "lookup",
        "annotations": {"readOnlyHint": True},
    })
    mutating = MCPTool(DummyClient(), {"name": "create"})

    assert readonly.read_only is True
    assert mutating.read_only is False


def test_mcp_tool_passes_idempotent_hint_as_unverified_capability():
    from krelcode.contracts.tool import SideEffectKind, ToolDescriptor
    from krelcode.execution.mcp.tools import MCPTool

    class DummyClient:
        name = "srv"

    hinted = MCPTool(DummyClient(), {
        "name": "create_ticket",
        "annotations": {"idempotentHint": True},
    })
    plain = MCPTool(DummyClient(), {"name": "create_ticket"})
    readonly = MCPTool(DummyClient(), {
        "name": "lookup",
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    })

    hinted_contract = ToolDescriptor.from_tool(hinted).side_effect
    assert hinted_contract.kind is SideEffectKind.EXTERNAL_STATE
    assert hinted_contract.replay_safe is False
    assert hinted_contract.idempotent is True
    assert hinted_contract.idempotency_capability == "request_key"
    # 外部注解不作为已验证能力：未提供 verified_at，重放仍要求 receipt 证据
    assert hinted_contract.capability_verified_at == 0.0
    assert hinted_contract.metadata.get("mcp_idempotent_hint") is True

    plain_contract = ToolDescriptor.from_tool(plain).side_effect
    assert plain_contract.idempotent is False
    assert plain_contract.idempotency_capability == "none"

    readonly_contract = ToolDescriptor.from_tool(readonly).side_effect
    assert readonly_contract.kind is SideEffectKind.NONE
