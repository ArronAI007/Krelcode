"""Lazy builtin business-command handler registry."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from importlib import import_module
from typing import Awaitable, Callable, cast

from ..context import CommandContext
from ..types import CommandResult, CommandSource

CommandHandler = Callable[[CommandContext], Awaitable[CommandResult]]

_HANDLERS: dict[str, tuple[str, str]] = {
    "help": ("session_ops", "handle_help"),
    "history": ("session_ops", "handle_history"),
    "tools": ("command_ops", "handle_tools"),
    "commands": ("command_ops", "handle_commands"),
    "session": ("session_ops", "handle_session"),
    "state": ("state_ops", "handle_state"),
    "status": ("runtime_ops", "handle_status"),
    "sessions": ("session_ops", "handle_sessions"),
    "tree": ("session_ops", "handle_tree"),
    "resume": ("session_ops", "handle_resume"),
    "fork": ("session_ops", "handle_fork"),
    "rewind": ("session_ops", "handle_rewind"),
    "timeline": ("session_ops", "handle_timeline"),
    "rename": ("session_ops", "handle_rename"),
    "delete": ("session_ops", "handle_delete"),
    "mcp": ("command_ops", "handle_mcp"),
    "agents": ("command_ops", "handle_agents"),
    "jobs": ("command_ops", "handle_jobs"),
    "lsp": ("configuration_ops", "handle_lsp"),
    "skills": ("extension_ops", "handle_skills"),
    "plugins": ("extension_ops", "handle_plugins"),
    "extensions": ("extension_ops", "handle_extensions"),
    "skill": ("extension_ops", "handle_skill"),
    "undo": ("configuration_ops", "handle_undo"),
    "cost": ("configuration_ops", "handle_cost"),
    "model": ("configuration_ops", "handle_model"),
    "output-style": ("configuration_ops", "handle_output_style"),
    "statusline": ("command_ops", "handle_statusline"),
    "allow": ("configuration_ops", "handle_allow"),
    "permissions": ("configuration_ops", "handle_permissions"),
    "context": ("context_ops", "handle_context"),
    "prompts": ("prompt_surface_ops", "handle_prompts"),
    "prompt-release": ("prompt_release_ops", "handle_prompt_release"),
    "telemetry": ("prompt_release_ops", "handle_telemetry"),
    "security-review": ("security_ops", "handle_security_review"),
    "memory": ("memory_ops", "handle_memory"),
    "knowledge": ("knowledge_ops", "handle_knowledge"),
    "web": ("configuration_ops", "handle_web"),
    "export": ("session_ops", "handle_export"),
    "compact": ("context_ops", "handle_compact"),
    "reset": ("session_ops", "handle_reset"),
}

_PROMPT_HANDLERS = {
    CommandSource.SKILL: ("extension_ops", "handle_skill_command"),
    CommandSource.CUSTOM: ("extension_ops", "handle_custom_command"),
    CommandSource.PLUGIN: ("extension_ops", "handle_plugin_command"),
    CommandSource.MCP: ("extension_ops", "handle_mcp_prompt_command"),
}


def _load_handler(module_name: str, attribute: str) -> CommandHandler:
    module = import_module(f"{__name__}.{module_name}")
    return cast(CommandHandler, getattr(module, attribute))


class _LazyHandlers(Mapping[str, CommandHandler]):
    def __init__(self) -> None:
        self._loaded: dict[str, CommandHandler] = {}

    def __getitem__(self, name: str) -> CommandHandler:
        loaded = self._loaded.get(name)
        if loaded is None:
            module_name, attribute = _HANDLERS[name]
            loaded = _load_handler(module_name, attribute)
            self._loaded[name] = loaded
        return loaded

    def __iter__(self) -> Iterator[str]:
        return iter(_HANDLERS)

    def __len__(self) -> int:
        return len(_HANDLERS)


BUILTIN_HANDLERS: Mapping[str, CommandHandler] = _LazyHandlers()


async def execute_prompt_command(ctx: CommandContext) -> CommandResult:
    """按 command source 选择动态 prompt handler。"""
    spec = ctx.command_registry.resolve(ctx.request.name)
    target = _PROMPT_HANDLERS.get(spec.source) if spec is not None else None
    if target is not None:
        handler = _load_handler(*target)
        return await handler(ctx)
    return CommandResult(
        handled=True,
        output=(f"  （未知 prompt 命令: /{ctx.request.name}）",),
    )


__all__ = ["BUILTIN_HANDLERS", "CommandHandler", "execute_prompt_command"]
