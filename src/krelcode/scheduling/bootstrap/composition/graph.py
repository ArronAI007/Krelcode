"""Explicit runtime composition graph for a bootstrapped application.

The graph separates process-facing runtime services from hot-reloadable
extension surfaces. It contains runtime-ready objects and narrow ports only;
construction belongs to ``bootstrap.application_stages``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Protocol, Tuple

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.decision.agent.usage import UsageTracker
from krelcode.core.events import EventBus
from krelcode.core.hooks import HookPort
from krelcode.core.redact import SecretRedactor
from krelcode.execution.capabilities import CapabilityRegistry
from krelcode.extensions import ExtensionRecord, ExtensionRegistry
from krelcode.scheduling.gateway.agent import AgentGateway
from krelcode.execution.plugins import PluginManager, PluginRecord
from krelcode.scheduling.runtime.environment import EnvironmentIdleReaper, EnvironmentPool, LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.state.session.commands.custom import CustomCommandManager
from krelcode.state.session.commands.ports import MCPSupervisorPort, ModelSwitchPort, SkillReloadPort
from krelcode.state.session.input import InputProcessor
from krelcode.state.session.runtime_ports import ApprovalBrokerPort, CheckpointPort, UserInputBrokerPort
from krelcode.execution.skills import SkillManager
from krelcode.scheduling.subagent.definition import AgentDefinitionManager


class TelemetryRuntimePort(Protocol):
    """Lifecycle surface required by the application host."""

    def attach(self, bus: EventBus) -> None: ...

    async def close(self) -> None: ...


class AuditorPort(Protocol):
    """Lifecycle surface required to detach an local auditor."""

    def detach(self) -> None: ...


class ObservabilityRuntimePort(Protocol):
    """Lifecycle surface for the isolated local event journal."""

    async def start(self) -> None: ...

    async def close(self) -> None: ...


class WebUIRuntimePort(Protocol):
    """Lifecycle surface for the CLI-hosted Web frontend."""

    def start(self) -> bool: ...

    def close(self) -> None: ...


class SLOBackgroundRuntimePort(Protocol):
    """Lifecycle surface for continuous SLO evaluation."""

    def start(self) -> bool: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class CoreRuntime:
    """Core services required to run and close one application instance."""

    runtime: AgentRuntime
    supervisor: Optional[MCPSupervisorPort]
    checkpoints: Optional[CheckpointPort]
    usage: UsageTracker
    model_switch: Optional[ModelSwitchPort]
    redactor: SecretRedactor
    input_processor: Optional[InputProcessor]
    approval_broker: Optional[ApprovalBrokerPort]
    input_broker: Optional[UserInputBrokerPort]
    hooks: Optional[HookPort]
    telemetry_runtime: TelemetryRuntimePort
    auditor: Optional[AuditorPort]
    loop: AgentLoop
    capabilities: Optional[CapabilityRegistry] = None
    agent_gateway: Optional[AgentGateway] = None
    environment_runtime: Optional[LocalEnvironmentProvisioner] = None
    environment_lifecycle: Optional[EnvironmentLifecycleDriver] = None
    environment_pool: Optional[EnvironmentPool] = None
    environment_reaper: Optional[EnvironmentIdleReaper] = None
    observability: Optional[ObservabilityRuntimePort] = None
    webui: Optional[WebUIRuntimePort] = None
    slo_monitor: Optional[SLOBackgroundRuntimePort] = None


@dataclass(frozen=True)
class ExtensionRuntime:
    """Hot-reloadable extension surfaces exposed to command/tool consumers."""

    plugin_manager: PluginManager
    skill_manager: SkillManager
    agent_definitions: AgentDefinitionManager
    extension_registry: ExtensionRegistry
    custom_commands: CustomCommandManager
    refresh: Callable[[], Tuple[ExtensionRecord, ...]]
    reload_skills: SkillReloadPort
    reload_plugins: Callable[[], Awaitable[Tuple[PluginRecord, ...]]]
    reload_custom_commands: Callable[[], CustomCommandManager]


@dataclass(frozen=True)
class RuntimeGraph:
    """The complete runtime object graph owned by one application instance."""

    core: CoreRuntime
    extensions: ExtensionRuntime


__all__ = [
    "AuditorPort",
    "CoreRuntime",
    "ExtensionRuntime",
    "ObservabilityRuntimePort",
    "SLOBackgroundRuntimePort",
    "RuntimeGraph",
    "TelemetryRuntimePort",
    "WebUIRuntimePort",
]
