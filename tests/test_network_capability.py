"""网络可达性是工具描述符的一等能力，而不是一份名单。

只读权限模式必须拒绝"只读但会联网"的工具。历史上这条判定只有一张硬编码名单
（`NETWORK_TOOLS`），新工具漏登记就会漏在危险侧。现在：

1. 工具类声明 ``network_access = True`` → `ToolDescriptor.from_tool` 推导；
2. 描述符字段是权威来源，策略层与工具池共用它；
3. `LEGACY_NETWORK_TOOLS` 只覆盖尚未声明的存量工具，且只允许缩小。
"""

from __future__ import annotations

import asyncio

import pytest

from krelcode.contracts.tool import (
    LEGACY_NETWORK_TOOLS,
    PermissionMode,
    RunMode,
    RuntimeSnapshot,
    SideEffectKind,
    ToolDescriptor,
    ToolSideEffectContract,
    ToolSource,
)
from krelcode.core.messages import ToolCall
from krelcode.execution.safety.policy import SandboxPolicy
from krelcode.execution.safety.tool_context import ToolContext


class DeclaredNetworkTool:
    name = "docs_lookup"
    read_only = True
    network_access = True


class UndeclaredTool:
    name = "brand_new_tool"
    read_only = True


class NetworkSideEffectTool:
    name = "remote_query"
    read_only = True
    side_effect_contract = ToolSideEffectContract(
        kind=SideEffectKind.NETWORK, replay_safe=True, idempotent=True)


def test_descriptor_derives_network_access_from_the_tool():
    assert ToolDescriptor.from_tool(DeclaredNetworkTool()).network_access is True
    assert ToolDescriptor.from_tool(UndeclaredTool()).network_access is False
    assert (
        ToolDescriptor.from_tool(NetworkSideEffectTool()).network_access is True)


def test_legacy_names_are_still_recognised():
    class LegacyWebFetch:
        name = "web_fetch"
        read_only = True

    assert ToolDescriptor.from_tool(LegacyWebFetch()).network_access is True
    assert "web_fetch" in LEGACY_NETWORK_TOOLS


@pytest.mark.parametrize("tool_name", sorted(LEGACY_NETWORK_TOOLS))
def test_legacy_network_tools_are_declared_by_their_implementations(tool_name):
    """存量名单只允许缩小：清单里的工具都必须在实现上声明 ``network_access``。"""
    from pathlib import Path

    root = Path(__file__).parent.parent / "src" / "krelcode"
    offenders = []
    for path in list(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if f'name = "{tool_name}"' not in text:
            continue
        if "network_access = True" not in text:
            offenders.append(str(path.relative_to(root)))
    assert not offenders, (
        f"{tool_name} 的实现（{offenders}）应改为声明 network_access = True，"
        "声明后即可把它从 LEGACY_NETWORK_TOOLS 删除")


def test_read_only_mode_denies_declared_network_tool(tmp_path):
    """核心修复：不在名单里、但声明了 network_access 的工具同样被拒绝。"""
    policy = SandboxPolicy(workspace_root=tmp_path)
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=PermissionMode.READ_ONLY),
        tool_descriptor=ToolDescriptor(read_only=True, network_access=True),
    )

    decision = asyncio.run(policy.check(
        ToolCall("c1", "docs_lookup", {"url": "https://example.com"}), ctx))

    assert decision.allowed is False
    assert "禁止有副作用的工具" in decision.reason


def test_read_only_mode_allows_local_read_only_tool(tmp_path):
    policy = SandboxPolicy(workspace_root=tmp_path)
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=PermissionMode.READ_ONLY),
        tool_descriptor=ToolDescriptor(read_only=True),
    )

    decision = asyncio.run(policy.check(
        ToolCall("c1", "read_file", {"path": "a.txt"}), ctx))

    assert decision.allowed is True


def test_review_run_mode_denies_declared_network_tool(tmp_path):
    policy = SandboxPolicy(workspace_root=tmp_path)
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(run_mode=RunMode.REVIEW),
        tool_descriptor=ToolDescriptor(read_only=True, network_access=True),
    )

    decision = asyncio.run(policy.check(
        ToolCall("c1", "docs_lookup", {"url": "https://example.com"}), ctx))

    assert decision.allowed is False


def test_tool_pool_uses_the_descriptor_flag():
    """工具池与策略层读同一字段：不会出现"界面已隐藏、策略仍放行"。"""
    from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool

    runtime = RuntimeSnapshot(permission_mode=PermissionMode.READ_ONLY)
    network = TurnToolPool._runtime_exclusion(
        "docs_lookup",
        ToolDescriptor(read_only=True, network_access=True),
        runtime,
    )
    local = TurnToolPool._runtime_exclusion(
        "read_file", ToolDescriptor(read_only=True), runtime)

    assert network is not None and network.code == "permission"
    assert local is None


def test_descriptor_network_flag_defaults_to_false():
    assert ToolDescriptor().network_access is False
    assert ToolDescriptor(source=ToolSource.MCP).network_access is False
