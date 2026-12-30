"""Gateway taxonomy and lazy boundary composition checks."""

from __future__ import annotations

from krelcode.contracts.gateway_decision import GatewayLayer
from krelcode.decision.governance.control_plane.core import (
    ByzantineQuorumCoordinator,
)
from krelcode.interfaces.channel.agui_gateway import (
    AGUIChannelServer,
    AGUIGateway,
    build_agui_channel_server,
    build_agui_gateway,
)
from krelcode.interfaces.channel.feishu_gateway import (
    FeishuChannelServer,
    FeishuGateway,
    build_feishu_channel_server,
    build_feishu_gateway,
)
from krelcode.scheduling.bootstrap.composition.gateways import (
    mcp_gateway_required,
)
from krelcode.scheduling.daemon.environment_gateway import (
    EnvironmentHttpGateway,
    EnvironmentHttpServer,
)
from krelcode.scheduling.gateway.a2a import (
    A2ARemoteAgentTransport,
    A2ARemoteTransport,
)


def test_core_gateway_layers_are_only_llm_mcp_agent() -> None:
    assert [item.value for item in GatewayLayer] == ["llm", "mcp", "agent"]


def test_edge_servers_keep_compatibility_aliases() -> None:
    assert AGUIGateway is AGUIChannelServer
    assert build_agui_gateway is build_agui_channel_server
    assert FeishuGateway is FeishuChannelServer
    assert build_feishu_gateway is build_feishu_channel_server
    assert EnvironmentHttpGateway is EnvironmentHttpServer
    assert A2ARemoteTransport is A2ARemoteAgentTransport


def test_mcp_gateway_is_lazy_unless_configured_or_enforced() -> None:
    assert mcp_gateway_required(policy_enforced=False) is False
    assert mcp_gateway_required(
        policy_enforced=True) is True
    assert mcp_gateway_required(
        policy_enforced=False,
        server_statuses=({"name": "docs"},),
    ) is True
    assert mcp_gateway_required(
        policy_enforced=False,
        mcp_config={"docs": {"command": "mcp-docs"}},
    ) is True


def test_bft_coordinator_is_exported_from_governance_facade() -> None:
    from krelcode.decision.governance import (
        ByzantineQuorumCoordinator as Exported,
    )

    assert Exported is ByzantineQuorumCoordinator


def test_gateway_mode_settings_and_resolution() -> None:
    from krelcode.core.settings import Settings

    default = Settings.from_config({})
    assert default.gateway.mode == "auto"

    configured = Settings.from_config({"gateway": {"mode": "distributed"}})
    assert configured.gateway.mode == "distributed"

    invalid = Settings.from_config({"gateway": {"mode": "unknown"}})
    assert invalid.gateway.mode == "auto"
    assert any(
        issue.section == "gateway" and issue.key == "mode"
        for issue in invalid.issues
    )

    from krelcode.scheduling.bootstrap.composition.gateways import (
        resolve_gateway_mode,
    )

    assert resolve_gateway_mode("auto", daemon=False) == "local"
    assert resolve_gateway_mode("auto", daemon=True) == "service"
    assert resolve_gateway_mode("distributed") == "distributed"
    try:
        resolve_gateway_mode("invalid")
    except ValueError as exc:
        assert "gateway.mode" in str(exc)
    else:
        raise AssertionError("invalid gateway mode must fail closed")
