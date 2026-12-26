"""Action-dispatch wrapper for read-only database migration inspection."""

from __future__ import annotations

from typing import Any, Dict

from krelcode.contracts.tool import ToolContext, ToolResult, ToolTier
from krelcode.core.tool_prompt import ToolPromptExample
from .database_migration import (
    MigrationInspectTool,
    MigrationOptions,
    MigrationValidateTool,
)


class MigrationActionTool:
    """Keep inspect/validate behind one discoverable read-only tool."""

    read_only = True
    tool_tier = ToolTier.DISCOVERABLE
    name = "migration_inspect"
    description = (
        "静态检查数据库迁移：action=inspect 发现框架与 revision，"
        "action=validate 额外分析破坏性操作、锁表风险和回滚证据；不连接数据库。"
    )
    prompt = """\
Use action=inspect before editing migrations or planning an application command.
Use action=validate to surface destructive operations, lock risks, and missing
rollback evidence. Neither action connects to a database or proves live state.
"""
    when_to_use = (
        "A task touches schema, migration history, or database state.",
        "A migration file must be risk-reviewed before applying it.",
    )
    when_not_to_use = (
        "Live database state is required; use a project-native read-only command.",
        "The task does not involve migrations.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Validate migration risk",
            input={"action": "validate", "path": "migrations"},
            description="Inspect and risk-review migration files without a database connection.",
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["inspect", "validate"],
                "description": "inspect 发现迁移；validate 额外做静态风险检查",
            },
            "path": {"type": "string", "maxLength": 500},
        },
        "required": ["path"],
        "additionalProperties": False,
    }

    def __init__(self, options: MigrationOptions) -> None:
        self.options = options

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "inspect").strip().lower()
        delegated = {key: value for key, value in args.items() if key != "action"}
        if action == "inspect":
            return await MigrationInspectTool(self.options).execute(delegated, ctx)
        if action == "validate":
            return await MigrationValidateTool(self.options).execute(delegated, ctx)
        return ToolResult(
            content=f"未知 migration_inspect action: {action}", is_error=True)
