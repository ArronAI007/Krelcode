"""Lifecycle hook dispatch around a tool call."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from krelcode.core.events import ErrorOccurred, HookTriggered, PermissionDenied
from krelcode.core.hooks import HookResult
from krelcode.contracts.tool import ToolContext, ToolResult
from krelcode.core.messages import ToolCall
from typing import Mapping, Optional


class LoopHooksMixin(object):
    async def run_lifecycle_hook(
        self, trigger: str, variables: dict[str, str],
    ) -> HookResult:
        """执行生命周期 Hook，并统一注入运行时上下文与审计事件。"""
        if self.services.core.hook_port is None:
            return HookResult()
        resolved = dict(variables)
        resolved.setdefault("workspace", str(self.services.core.tool_context.workspace_root))
        try:
            result = await self.services.core.hook_port.run_lifecycle(trigger, resolved)
        except Exception as exc:
            await self._emit(ErrorOccurred(
                f"{type(exc).__name__}: {exc}", f"hook.{trigger}"))
            return HookResult()
        if result.context:
            self.add_runtime_context(result.context, source=trigger)
        if result.matched:
            await self._emit(HookTriggered(
                trigger, True, result.blocked, "", result.reason,
                result.system_message))
        return result


    async def _before_tool_hook(self, tool_call: ToolCall) -> HookResult:
        if self.services.core.hook_port is None:
            return HookResult()
        try:
            result = await self.services.core.hook_port.before_tool(tool_call)
        except Exception as exc:
            await self._emit(ErrorOccurred(
                f"{type(exc).__name__}: {exc}", "hook.pre_tool_use"))
            return HookResult()
        if result.matched:
            await self._emit(HookTriggered(
                "pre_tool_use", True, result.blocked, tool_call.name,
                result.reason, result.system_message))
        return result


    async def _after_tool_hook(
        self, tool_call: ToolCall, result: ToolResult,
    ) -> HookResult:
        if self.services.core.hook_port is None:
            return HookResult()
        try:
            hook_result = await self.services.core.hook_port.after_tool(
                tool_call, result.content, result.is_error)
        except Exception as exc:
            await self._emit(ErrorOccurred(
                f"{type(exc).__name__}: {exc}", "hook.post_tool_use"))
            return HookResult()
        if hook_result.matched:
            await self._emit(HookTriggered(
                "post_tool_use", True, hook_result.blocked, tool_call.name,
                hook_result.reason, hook_result.system_message))
        return hook_result
