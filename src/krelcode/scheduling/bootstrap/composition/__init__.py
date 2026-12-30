"""Composition package with a lazily loaded stable public facade."""

from __future__ import annotations

from importlib import import_module as _import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .daemon import (
        build_daemon_agent_runtime as build_daemon_agent_runtime,
        build_parser as build_parser,
    )
    from .extensions import (
        build_custom_command_manager as build_custom_command_manager,
        build_plugin_manager as build_plugin_manager,
        build_skill_manager as build_skill_manager,
        compose_hook_specs as compose_hook_specs,
        configured_skill_paths as configured_skill_paths,
    )
    from .gateway_policy import (
        build_gateway_policy_snapshot as build_gateway_policy_snapshot,
    )
    from .gateways import (
        configured_agent_gateway_quota as configured_agent_gateway_quota,
        install_agent_gateway as install_agent_gateway,
        install_strict_mcp_gateway as install_strict_mcp_gateway,
        install_mcp_gateway as install_mcp_gateway,
        mcp_gateway_required as mcp_gateway_required,
        resolve_gateway_mode as resolve_gateway_mode,
    )
    from .graph import (
        CoreRuntime as CoreRuntime,
        ExtensionRuntime as ExtensionRuntime,
        RuntimeGraph as RuntimeGraph,
    )
    from .mcp import (
        build_mcp_roots as build_mcp_roots,
        build_mcp_sampler as build_mcp_sampler,
        compose_mcp_config as compose_mcp_config,
    )
    from .memory import (
        resolve_auto_memory_mode as resolve_auto_memory_mode,
        resolve_auto_memory_thresholds as resolve_auto_memory_thresholds,
    )
    from .model_routing import (
        build_model_aliases as build_model_aliases,
        build_model_routing_plans as build_model_routing_plans,
        model_routing_mode as model_routing_mode,
        routing_provider_targets as routing_provider_targets,
    )
    from .model_switcher import build_model_switcher as build_model_switcher
    from .providers import build_llm as build_llm
    from .release_manifest import (
        build_runtime_release_manifest as build_runtime_release_manifest,
    )
    from .runtime import build_loop as build_loop
    from .security import (
        build_execution_sandbox as build_execution_sandbox,
        build_policy as build_policy,
        resolve_permission_mode as resolve_permission_mode,
        resolve_run_mode as resolve_run_mode,
    )
    from .services import (
        PersistenceServices as PersistenceServices,
        RuntimeServiceBinder as RuntimeServiceBinder,
        RuntimeServices as RuntimeServices,
    )
    from .subagents import build_subagent_llm_resolver as build_subagent_llm_resolver
    from .tools import default_tools as default_tools
    from krelcode.decision.llm.registry import create_provider as create_provider, resolve_settings as resolve_settings
    from krelcode.state.session.restore import restore_session as restore_session

_EXPORTS = {
    "CoreRuntime": ".graph",
    "ExtensionRuntime": ".graph",
    "RuntimeGraph": ".graph",
    "build_daemon_agent_runtime": ".daemon",
    "build_parser": ".daemon",
    "configured_agent_gateway_quota": ".gateways",
    "install_agent_gateway": ".gateways",
    "install_strict_mcp_gateway": ".gateways",
    "install_mcp_gateway": ".gateways",
    "mcp_gateway_required": ".gateways",
    "resolve_gateway_mode": ".gateways",
    "build_custom_command_manager": ".extensions",
    "build_plugin_manager": ".extensions",
    "build_skill_manager": ".extensions",
    "compose_hook_specs": ".extensions",
    "configured_skill_paths": ".extensions",
    "build_mcp_roots": ".mcp",
    "build_mcp_sampler": ".mcp",
    "compose_mcp_config": ".mcp",
    "resolve_auto_memory_mode": ".memory",
    "resolve_auto_memory_thresholds": ".memory",
    "build_model_switcher": ".model_switcher",
    "build_model_aliases": ".model_routing",
    "build_model_routing_plans": ".model_routing",
    "model_routing_mode": ".model_routing",
    "routing_provider_targets": ".model_routing",
    "build_llm": ".providers",
    "build_runtime_release_manifest": ".release_manifest",
    "build_gateway_policy_snapshot": ".gateway_policy",
    "build_loop": ".runtime",
    "PersistenceServices": ".services",
    "RuntimeServiceBinder": ".services",
    "RuntimeServices": ".services",
    "build_execution_sandbox": ".security",
    "build_policy": ".security",
    "resolve_permission_mode": ".security",
    "resolve_run_mode": ".security",
    "build_subagent_llm_resolver": ".subagents",
    "default_tools": ".tools",
    "create_provider": "krelcode.decision.llm.registry",
    "resolve_settings": "krelcode.decision.llm.registry",
    "restore_session": "krelcode.state.session.restore",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> object:
    relative = _EXPORTS.get(name)
    if relative is None:
        raise AttributeError(name)
    module = _import_module(relative, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
