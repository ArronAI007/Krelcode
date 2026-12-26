"""Consolidated read/control tools for parent-facing subagent management."""

from __future__ import annotations

from typing import Any, Dict, List, cast

from krelcode.contracts.tool import ToolContext, ToolResult, ToolTier
from krelcode.core.tool_prompt import ToolPromptExample
from .contracts import SubagentManagerPort
from .tools import (
    GetAgentFeedTool,
    KillAgentTool,
    ListAgentDefinitionsTool,
    ListAgentsTool,
    PauseAgentTool,
    ResumeAgentTool,
    SendToAgentTool,
    SpawnAgentTool,
    WaitAgentTool,
)


_AGENT_READ_ACTIONS: Dict[str, Any] = {
    "wait": WaitAgentTool,
    "feed": GetAgentFeedTool,
    "list": ListAgentsTool,
    "definitions": ListAgentDefinitionsTool,
}
_AGENT_CONTROL_ACTIONS: Dict[str, Any] = {
    "send": SendToAgentTool,
    "pause": PauseAgentTool,
    "resume": ResumeAgentTool,
    "kill": KillAgentTool,
}


class AgentReadTool:
    """Read-only subagent observation: wait, feed, list and definitions."""

    read_only = True
    tool_tier = ToolTier.DISCOVERABLE
    name = "agent_read"
    description = (
        "读取子代理状态与结果：wait 等待完成、feed 查看事件流、list 列出活跃"
        "子代理、definitions 列出可用角色定义。所有操作只读。"
    )
    prompt = """\
Use agent_read for observation only. Use bounded waits only when the next parent
step depends on a child result; otherwise list/feed to inspect progress and keep
working. Never treat an intermediate feed line as completion.
"""
    when_to_use = (
        "A delegated result or current subagent state is needed.",
        "An agent definition catalog must be inspected before spawning.",
    )
    when_not_to_use = (
        "Starting, messaging, pausing, resuming, or killing an agent is required.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Inspect current subagents",
            input={"action": "list"},
            description="Recover ids and statuses before deciding to wait or intervene.",
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": sorted(_AGENT_READ_ACTIONS),
                "description": "wait/feed/list/definitions",
            },
            "agent_id": {
                "type": "string",
                "description": "wait/feed 的目标 agent id；wait 支持逗号分隔",
            },
            "timeout": {"type": "number", "description": "wait 的最长秒数"},
        },
        "required": ["action"],
        "additionalProperties": True,
    }

    def __init__(self, manager: SubagentManagerPort) -> None:
        self.manager = manager
        self._actions = {
            name: cls(manager) for name, cls in _AGENT_READ_ACTIONS.items()
        }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "list").strip().lower()
        tool = self._actions.get(action)
        if tool is None:
            return ToolResult(
                content=f"未知 agent_read action: {action}", is_error=True)
        return cast(ToolResult, await tool.execute(
            {key: value for key, value in args.items() if key != "action"},
            ctx,
        ))


class AgentControlTool:
    """Mutating subagent lifecycle: send, pause, resume and kill."""

    tool_tier = ToolTier.DISCOVERABLE
    name = "agent_control"
    description = (
        "管理已启动子代理：send 发送补充指令、pause 暂停、resume 恢复、"
        "kill 终止。启动和等待分别使用 spawn_agent / agent_read。"
    )
    prompt = """\
Use agent_control only on an existing agent id. Prefer observation before
intervention: inspect feed/state, then send a narrow correction or pause. Kill
only when the task is obsolete, unsafe, or unrecoverable, and report partial
evidence afterward.
"""
    when_to_use = (
        "An existing subagent needs a correction, pause, resume, or termination.",
    )
    when_not_to_use = (
        "The agent has not been spawned; use spawn_agent first.",
        "Only its result or status is needed; use agent_read.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Send a narrow correction",
            input={"action": "send", "agent_id": "agent-01", "message": "Do not edit provider adapters."},
            description="Correct one existing delegated task without restarting it.",
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": sorted(_AGENT_CONTROL_ACTIONS),
                "description": "send/pause/resume/kill",
            },
            "agent_id": {"type": "string", "description": "目标 agent id"},
            "message": {"type": "string", "description": "send 的补充指令"},
        },
        "required": ["action", "agent_id"],
        "additionalProperties": True,
    }

    def __init__(self, manager: SubagentManagerPort) -> None:
        self.manager = manager
        self._actions = {
            name: cls(manager) for name, cls in _AGENT_CONTROL_ACTIONS.items()
        }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        tool = self._actions.get(action)
        if tool is None:
            return ToolResult(
                content=f"未知 agent_control action: {action}", is_error=True)
        return cast(ToolResult, await tool.execute(
            {key: value for key, value in args.items() if key != "action"},
            ctx,
        ))


def build_subagent_runtime_tools(manager: Any) -> List[Any]:
    """Canonical parent-facing surface: spawn + read + control."""
    return [SpawnAgentTool(manager), AgentReadTool(manager), AgentControlTool(manager)]
