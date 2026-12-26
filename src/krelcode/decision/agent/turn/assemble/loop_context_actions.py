"""Context and attachment refresh actions exposed by the turn engine."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from typing import Callable, Iterable, Mapping, Optional

from krelcode.decision.agent.context.attachments import ContextAttachment, ContextAttachmentDiff, ContextAttachmentKind
from krelcode.decision.agent.context.working_context import WorkingContextSnapshot
from krelcode.decision.agent.context.workspace import WorkspaceContext
from krelcode.contracts.context_manifest import ContextManifest
from krelcode.core.messages import Message


class LoopContextActionsMixin(object):
    runtime_context: list[str]
    def rebuild_working_context(self) -> WorkingContextSnapshot:
        """Rebuild session-scoped working facts after resume/fork/rewind."""
        snapshot = self.services.context.working_context.rebuild_from_history(
            self.history)
        if self.services.context.manager is not None:
            self.services.context.manager.rebuild_state(self.history)
        return snapshot


    async def refresh_workspace_context(self) -> WorkspaceContext:
        return await self.context_coordinator.refresh_workspace_context()


    def sync_context_attachments(
        self,
        *,
        include_environment: bool = True,
        include_catalogs: bool = True,
        include_mcp: bool = True,
        include_contract: bool = True,
        include_reminders: bool = True,
    ) -> ContextAttachmentDiff:
        return self.context_coordinator.sync_context_attachments(
            include_environment=include_environment,
            include_catalogs=include_catalogs,
            include_mcp=include_mcp,
            include_contract=include_contract,
            include_reminders=include_reminders,
        )


    def _sync_mode_permission_contract(self) -> None:
        self.context_coordinator.sync_mode_permission_contract()


    def _sync_catalog_attachment(
        self,
        kind: ContextAttachmentKind,
        manager: object | None,
        builder: Callable[
            [object, Optional[ContextAttachment]], Optional[ContextAttachment]
        ],
    ) -> None:
        self.context_coordinator._sync_catalog_attachment(kind, manager, builder)


    def add_runtime_context(self, contents: Iterable[str], source: str = "hook") -> int:
        """注入不写入历史快照的运行时上下文（SessionStart/Compact Hook）。"""
        added = 0
        current_chars = sum(len(item) for item in self.runtime_context)
        for content in contents:
            text = str(content).strip()
            if not text or current_chars >= 16_000:
                continue
            remaining = 16_000 - current_chars
            clipped = text[:remaining]
            self.runtime_context.append(clipped)
            current_chars += len(clipped)
            added += 1
        return added
