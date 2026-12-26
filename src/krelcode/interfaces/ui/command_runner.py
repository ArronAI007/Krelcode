"""Command dispatch for the foreground conversation host."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.state.session.commands import CommandResult
from krelcode.state.session.commands.ports import MCPReloadPort, MCPSupervisorPort, ModelSwitchPort, SkillManagerPort, SkillReloadPort, SubagentManagerCommandPort, UsageTrackerPort
from krelcode.state.session.controller import SessionController
from krelcode.state.session.input import InputAction, InputProcessor
from krelcode.state.session.runtime_ports import CheckpointPort
from krelcode.state.session.state import SessionViewState
from .command_dispatch import _handle_command
from .render import StreamRenderer
from .repl_surface import handle_plan_command
from .repl_primitives import PromptWriter
from .terminal_presenter import TerminalPresenter


async def run_command(
    action: InputAction,
    *,
    loop: AgentLoop,
    renderer: StreamRenderer,
    prompt: PromptWriter,
    state: SessionViewState,
    presenter: TerminalPresenter,
    controller: SessionController,
    processor: InputProcessor,
    session_path: str | None,
    sessions_dir: Optional[Path],
    mcp_supervisor: Optional[MCPSupervisorPort],
    mcp_reload: Optional[MCPReloadPort],
    subagents: Optional[SubagentManagerCommandPort],
    checkpoints: Optional[CheckpointPort],
    usage: Optional[UsageTrackerPort],
    workspace_root: Path,
    model_switch: Optional[ModelSwitchPort],
    skills: Optional[SkillManagerPort],
    skills_reload: Optional[SkillReloadPort],
) -> CommandResult | bool:
    if action.command == "/plan":
        prompt.hide()
        plan_result = handle_plan_command(
            action.arguments,
            controller.plan_manager,
            state,
            allow_actions=not state.is_running,
            schedule_workflow=controller.schedule_plan_workflow,
        )
        if not presenter.show_command_output(tuple(plan_result.output)):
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
        overlay_output=presenter.show_command_overlay,
        panel_output=presenter.show_command_output)
    if action.command == "/memory":
        presenter.refresh_memory_cache()
    return result if result is not None else False


__all__ = ["run_command"]
