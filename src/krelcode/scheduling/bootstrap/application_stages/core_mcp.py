"""MCP control-plane construction for the core bootstrap stage."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, cast

from krelcode.decision.agent.turn.assemble.runtime_services import MCPServicePort
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.prompt.prompt_surface_contract import PromptSurfaceExecutor
from krelcode.config import load_config_layers
from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import ChangeApproval, ChangeCandidate, ChangeType, EvaluationCheck, EvaluationReport, RollbackManifest
from krelcode.core.redact import SecretRedactor
from krelcode.decision.governance.audit.audit import ComplianceAuditor
from krelcode.scheduling.gateway.audit import ComplianceAuditGatewayAdapter
from krelcode.decision.governance.change_pipeline import DefaultAdmissionGate
from krelcode.decision.governance.control_plane.helpers import governance_for_change
from krelcode.execution.mcp.supervisor import MCPSupervisor
from krelcode.state.session.elicitation_bridge import MCPElicitationBridge
from krelcode.state.session.interactions import UserInputBroker
from ..composition import (
    build_mcp_roots,
    build_mcp_sampler,
    install_strict_mcp_gateway,
    install_mcp_gateway,
    mcp_gateway_required,
)
from .context import ApplicationBuildContext, RuntimeConfigComposer


@dataclass(frozen=True)
class CoreMCPRuntime:
    supervisor: MCPSupervisor
    composer: RuntimeConfigComposer
    reload: Callable[[], Awaitable[Sequence[str]]]


async def build_core_mcp_runtime(
    context: ApplicationBuildContext,
    loop: AgentLoop,
    *,
    input_broker: Optional[UserInputBroker],
    redactor: SecretRedactor,
    auditor: Optional[ComplianceAuditor],
) -> CoreMCPRuntime:
    elicitor = (
        MCPElicitationBridge(
            input_broker,
            loop.bus.emit,
            redactor=redactor,
        )
        if input_broker is not None else None
    )
    mcp_egress_settings = context.settings.mcp_egress
    environment_settings = context.settings.environment
    supervisor = MCPSupervisor(
        loop.registry,
        log=context.note,
        sampler=build_mcp_sampler(loop.llm),
        roots=build_mcp_roots(loop.tool_context.workspace_root),
        elicitor=elicitor,
        redactor=redactor,
        prompt_surface_registry=loop.prompt_surface_registry,
        prompt_surface_executor=PromptSurfaceExecutor(),
        require_http_egress_proxy=context.local_policy.enabled,
        default_egress_proxy_url=(
            mcp_egress_settings.proxy_url
            or environment_settings.egress_proxy_url),
        default_egress_allowed_domains=(
            mcp_egress_settings.allowed_domains),
        require_secret_refs=context.local_policy.enabled,
        call_observer=getattr(loop.llm, "metrics", None),
    )
    loop.mcp_supervisor = cast(MCPServicePort, supervisor)
    composer = RuntimeConfigComposer(loop, context.config)
    if not context.args.no_mcp:
        await supervisor.sync(composer.merged_mcp_config())
        loop.sync_context_attachments(include_mcp=True)
    shared_quota = loop.services.core.gateway_quota
    mcp_gateway_installed = False

    def _mcp_gateway_needed() -> bool:
        return mcp_gateway_required(
            policy_enforced=context.local_policy.enabled,
            server_statuses=supervisor.status(),
            mcp_config=composer.merged_mcp_config(),
        )

    def _install_mcp_boundary() -> None:
        nonlocal mcp_gateway_installed
        if context.local_policy.enabled:
            install_strict_mcp_gateway(
                loop,
                supervisor,
                context.local_policy,
                quota=shared_quota,
                audit=(
                    ComplianceAuditGatewayAdapter(auditor)
                    if auditor is not None else None
                ),
            )
        else:
            install_mcp_gateway(loop, supervisor, quota=shared_quota)
        mcp_gateway_installed = True

    if _mcp_gateway_needed():
        _install_mcp_boundary()

    async def reload_mcp() -> Sequence[str]:
        """Reload layered MCP config, synchronize servers, then refresh prompts."""
        before = {"servers": supervisor.status()}
        candidate = ChangeCandidate(
            change_type=ChangeType.MCP_SERVER,
            target="mcp:reload",
            before=before,
            after={"action": "reload_layered_config"},
            risk=RiskLevel.HIGH,
            affected_artifacts=(
                {"kind": "mcp_catalog"},
                {"kind": "tool_catalog"},
            ),
        )
        admission = DefaultAdmissionGate().admit(
            candidate,
            evaluation=EvaluationReport.from_checks(
                candidate.candidate_id,
                [EvaluationCheck(
                    name="mcp_reload_requested",
                    passed=True,
                    reason="explicit /mcp reload",
                    score=1.0,
                )],
            ),
            approval=ChangeApproval(
                approved=True,
                actor="session-user",
                reason="用户显式执行 /mcp reload",
                scope="mcp-catalog",
            ),
            rollback=RollbackManifest(
                candidate_id=candidate.candidate_id,
                snapshot=before,
                instructions="恢复 before 中的 MCP 配置并重启服务器",
            ),
            governance_decision=governance_for_change(
                candidate, tool_context=loop.tool_context),
        )
        if not admission.admitted:
            context.note(f"[mcp] 热更新未准入: {admission.reason}")
            return ()
        new_bundle = load_config_layers(
            workspace=Path(context.args.workspace),
            explicit_path=context.config_path,
        )
        composer.update(new_bundle.data)
        await supervisor.sync(composer.merged_mcp_config(new_bundle.data))
        restarted = await supervisor.check_and_restart()
        await supervisor.refresh_prompts()
        if not mcp_gateway_installed and _mcp_gateway_needed():
            _install_mcp_boundary()
        loop.sync_context_attachments(include_mcp=True)
        refresh = loop.extension_refresh
        if refresh is not None:
            refresh()
        return restarted

    return CoreMCPRuntime(
        supervisor=supervisor,
        composer=composer,
        reload=reload_mcp,
    )


__all__ = ["CoreMCPRuntime", "build_core_mcp_runtime"]
