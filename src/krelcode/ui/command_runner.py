"""Command dispatch for the foreground conversation host."""

from __future__ import annotations

from typing import Any

from ..agent.turn.entry.loop import AgentLoop
from ..session.commands import CommandResult
from ..session.controller import SessionController
from ..session.input import InputAction, InputProcessor
from ..session.state import SessionViewState
from .command_dispatch import _handle_command
from .render import StreamRenderer
from .repl_surface import handle_plan_command
from .terminal_presenter import TerminalPresenter


async def run_command(
    action: InputAction,
    *,
    loop: AgentLoop,
    renderer: StreamRenderer,
    prompt: object,
    state: SessionViewState,
    presenter: TerminalPresenter,
    controller: SessionController,
    processor: InputProcessor,
    session_path: str | None,
    sessions_dir: Any,
    mcp_supervisor: Any,
    mcp_reload: Any,
    subagents: Any,
    checkpoints: Any,
    usage: Any,
    workspace_root: Any,
    model_switch: Any,
    skills: Any,
    skills_reload: Any,
) -> CommandResult | bool:
    if action.command == "/plan":
        hide = getattr(prompt, "hide", None)
        if callable(hide):
            hide()
        plan_result = handle_plan_command(
            action.arguments,
            controller.plan_manager,
            state,
            allow_actions=not state.is_running,
        )
        for line in plan_result.output:
            print(line)
        return plan_result if plan_result.run_prompt is not None else False
    result = await _handle_command(
        action.text, loop, renderer,
        session_path=session_path, sessions_dir=sessions_dir,
        mcp_supervisor=mcp_supervisor, mcp_reload=mcp_reload,
        subagents=subagents, checkpoints=checkpoints, usage=usage,
        restore_session=None, workspace_root=workspace_root,
        model_switch=model_switch, skills=skills,
        skills_reload=skills_reload, controller=controller,
        command_registry=processor.command_registry,
        diff_handler=presenter.handle_diff_command,
        overlay_output=presenter.show_command_overlay)
    if action.command == "/memory":
        presenter.refresh_memory_cache()
    return result if result is not None else False


__all__ = ["run_command"]
