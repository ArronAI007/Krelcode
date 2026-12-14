"""Observability, Web UI and capability surfaces for the core build stage."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Optional, cast

from ...agent.turn.entry.loop import AgentLoop
from ...capabilities import CapabilityRegistry
from ...contracts.runtime_release import RuntimeReleaseManifest
from ...contracts.runtime_task import RunMode
from ...core.redact import SecretRedactor
from ...enterprise.audit import ComplianceAuditor
from ...enterprise.audit_archive import AuditArchive
from ...mcp.supervisor import MCPSupervisor
from ...observability import ObservabilitySink
from ...skills import SkillManager
from ...webui.service import WebUIOptions, WebUIService
from ..composition.webui import build_webui_service
from .context import ApplicationBuildContext
from .core_infrastructure import build_observability_sink


@dataclass(frozen=True)
class CoreSurfaces:
    observability: Optional[ObservabilitySink]
    webui: Optional[WebUIService]
    capabilities: CapabilityRegistry
    skill_manager: SkillManager


async def build_core_surfaces(
    context: ApplicationBuildContext,
    loop: AgentLoop,
    *,
    redactor: SecretRedactor,
    runtime_release: RuntimeReleaseManifest,
    tool_names: tuple[str, ...],
    auditor: Optional[ComplianceAuditor],
    supervisor: MCPSupervisor,
) -> CoreSurfaces:
    observability = await build_observability_sink(
        context=context,
        loop=loop,
        redactor=redactor,
        runtime_release=runtime_release,
        tool_names=tool_names,
    )
    webui_options = WebUIOptions.from_args_and_config(
        context.args,
        context.config,
        interactive=(
            context.run_mode is RunMode.REPL and sys.stdin.isatty()
        ),
    )
    webui = build_webui_service(
        loop,
        context,
        options=webui_options,
        observability=observability,
        audit_path=(
            auditor.path
            if auditor is not None and auditor.enabled else None
        ),
        audit_reader=(
            AuditArchive(auditor.path)
            if auditor is not None and auditor.enabled else None),
    )
    skill_manager = cast(SkillManager, loop.skill_manager)
    definitions = loop.agent_definitions

    def capability_skills() -> tuple[object, ...]:
        return tuple(skill_manager.list())

    def capability_agents() -> tuple[object, ...]:
        return tuple(definitions.list()) if definitions is not None else ()

    capabilities = CapabilityRegistry(
        tools=loop.registry,
        mcp_servers=supervisor.status,
        skills=capability_skills,
        agent_definitions=capability_agents,
    )
    return CoreSurfaces(
        observability=observability,
        webui=webui,
        capabilities=capabilities,
        skill_manager=skill_manager,
    )


__all__ = ["CoreSurfaces", "build_core_surfaces"]
