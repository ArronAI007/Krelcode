"""Regression: default contracts must allow configured web tools."""

from __future__ import annotations

from types import SimpleNamespace

from krelcode.contracts.agent import AgentContractFactory
from krelcode.contracts.agent_authority import ApprovalDecision, AuthorityEnvelope
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.identity import RuntimeSandboxBinding
from krelcode.subagent.authority import (
    build_subagent_authority,
    parent_authority_envelope,
)


def _app():
    return ApplicationRequestFactory.from_input_source(
        "headless", goal="research open source memory frameworks")


def test_default_contract_authority_allows_web_tools_without_sandbox_network():
    contract = AgentContractFactory.from_application(
        _app(),
        sandbox=RuntimeSandboxBinding(network=False),
    )
    assert "network" in contract.authority.allowed_systems
    assert contract.authority.network_allowed is True
    for name in ("web_search", "web_fetch"):
        decision = contract.authority.evaluate_tool(
            name, {"query": "agent memory"}, tool_source="web")
        assert decision.decision is ApprovalDecision.ALLOW, decision.reason


def test_explicit_tool_allowlist_controls_network_system():
    denied = AgentContractFactory.from_application(
        _app(),
        sandbox=RuntimeSandboxBinding(network=False),
        tool_allowlist=("read_file", "grep"),
    )
    assert "network" not in denied.authority.allowed_systems
    assert denied.authority.network_allowed is False
    decision = denied.authority.evaluate_tool(
        "web_search", {"query": "x"}, tool_source="web")
    assert decision.decision is ApprovalDecision.DENY
    assert "系统不在契约允许范围: network" in decision.reason

    allowed = AgentContractFactory.from_application(
        _app(),
        sandbox=RuntimeSandboxBinding(network=False),
        tool_allowlist=("read_file", "web_search"),
    )
    assert "network" in allowed.authority.allowed_systems
    assert allowed.authority.network_allowed is True
    assert allowed.authority.evaluate_tool(
        "web_search", {"query": "x"}, tool_source="web"
    ).decision is ApprovalDecision.ALLOW


def test_subagent_authority_derives_network_from_web_tools():
    from krelcode.contracts.delegation import DelegationContract, DelegationScope

    web_tool = SimpleNamespace(name="web_search")
    catalog = [SimpleNamespace(name="read_file"), web_tool]
    parent = parent_authority_envelope(
        catalog=catalog,
        tool_allowlist=None,
        mcp_allowlist=None,
        offered_mcp=(),
        network_allowed=False,
    )
    assert "network" in parent.allowed_systems
    assert parent.network_allowed is True
    assert parent.evaluate_tool(
        "web_search", {"query": "x"}, tool_source="web").decision is (
            ApprovalDecision.ALLOW)

    contract = DelegationContract(
        objective="search docs", scope=DelegationScope())
    child = build_subagent_authority(
        contract,
        tools=[web_tool],
        mcp_servers=(),
        network_allowed=False,
    )
    assert child.network_allowed is True
    assert child.evaluate_tool(
        "web_search", {"query": "x"}, tool_source="web").decision is (
            ApprovalDecision.ALLOW)

    read_only_child = build_subagent_authority(
        contract,
        tools=[SimpleNamespace(name="read_file")],
        mcp_servers=(),
        network_allowed=False,
    )
    assert read_only_child.network_allowed is False
    assert read_only_child.evaluate_tool(
        "web_search", {"query": "x"}, tool_source="web").decision is (
            ApprovalDecision.DENY)
    assert isinstance(parent, AuthorityEnvelope)
