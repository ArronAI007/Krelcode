"""Workspace, attachment and permission-contract synchronisation for a context turn."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from dataclasses import replace
from typing import Callable, Optional
from krelcode.decision.agent.context.attachments import ContextAttachment, ContextAttachmentDiff, ContextAttachmentKind, agent_catalog_attachment, attachment_id, date_attachment, environment_attachments, mcp_instructions_attachment, mode_permission_contract_attachment, skill_catalog_attachment, token_budget_reminder_attachment
from krelcode.decision.agent.context.workspace import WorkspaceContext, build_workspace_context_bundle
from krelcode.decision.agent.context.context_plan import history_digest
from krelcode.decision.agent.prompt.fragments import is_rule_fragment, refresh_registry_snapshot, sync_rule_fragments, workspace_rule_fragments
from krelcode.contracts.safety import build_mode_permission_contract


class ContextWorkspaceSyncMixin:
        async def refresh_workspace_context(self) -> WorkspaceContext:
            """Reload rules and replace only changed environment attachments."""
            host = self.host
            options = getattr(host, "context_options", None)
            rule_loader = getattr(host, "rule_loader", None)
            bundle = await build_workspace_context_bundle(
                self.dependencies.workspace_root,
                options=options,
                rule_loader=rule_loader,
            )
            host.workspace_context = bundle
            registry = getattr(host, "prompt_registry", None)
            if registry is not None:
                rules = workspace_rule_fragments(bundle)
                current = tuple(
                    fragment for fragment in registry.list()
                    if is_rule_fragment(fragment)
                )
                if current != rules:
                    sync_rule_fragments(registry, bundle)
                    refresh_registry_snapshot(host)
            self.sync_context_attachments()
            host.pending_context_refresh = False
            current_plan = getattr(host, "last_context_plan", None)
            if current_plan is not None:
                host.last_context_plan = replace(
                    current_plan,
                    history_digest=self._plan_history_digest(host))
            return bundle


        def _plan_history_digest(self, host: object) -> str:
            """复用增量缓存的 digest（与 history_digest 逐字节一致，但 O(新增)）。"""
            coordinator = getattr(host, "context_coordinator", None)
            metrics = getattr(coordinator, "history_metrics", None)
            if metrics is not None:
                return metrics.measure(host.history).digest
            return history_digest(host.history)

        def sync_context_attachments(
            self,
            *,
            include_environment: bool = True,
            include_catalogs: bool = True,
            include_mcp: bool = True,
            include_contract: bool = True,
            include_reminders: bool = True,
        ) -> ContextAttachmentDiff:
            """Replace only attachments whose semantic content changed."""
            host = self.host
            previous = host.context_attachments.snapshot()

            if include_environment:
                try:
                    bundle = host.workspace_context
                    environment_ids = {
                        attachment_id(ContextAttachmentKind.ENVIRONMENT_SNAPSHOT),
                        attachment_id(ContextAttachmentKind.ENVIRONMENT_DELTA),
                    }
                    has_environment = (
                        bundle is not None
                        and any(section.name != "rules" for section in bundle.sections)
                    )
                    if has_environment and bundle is not None:
                        snapshot_id = attachment_id(
                            ContextAttachmentKind.ENVIRONMENT_SNAPSHOT)
                        changed = environment_attachments(
                            bundle, host.context_attachments.get(snapshot_id))
                        for item in changed:
                            host.context_attachments.upsert(item)
                    else:
                        for item_id in environment_ids:
                            host.context_attachments.remove(item_id)
                except Exception:
                    pass

            if include_catalogs:
                intent = getattr(host, "_turn_intent", None)
                task_goal = str(getattr(intent, "task_goal", "") or "")
                self._sync_catalog_attachment(
                    ContextAttachmentKind.SKILL_CATALOG_DELTA,
                    getattr(host, "skill_manager", None),
                    skill_catalog_attachment,
                    task_goal=task_goal,
                )
                self._sync_catalog_attachment(
                    ContextAttachmentKind.AGENT_CATALOG_DELTA,
                    getattr(host, "agent_definitions", None),
                    agent_catalog_attachment,
                )

            if include_mcp:
                self._sync_catalog_attachment(
                    ContextAttachmentKind.MCP_INSTRUCTIONS_DELTA,
                    getattr(host, "mcp_supervisor", None),
                    mcp_instructions_attachment,
                )

            if include_contract:
                self.sync_mode_permission_contract()

            if include_reminders:
                try:
                    today = (
                        self.dependencies.today_provider()
                        if self.dependencies.today_provider is not None else None
                    )
                except Exception:
                    today = None
                host.context_attachments.upsert(date_attachment(today))
                token_budget_id = attachment_id(
                    ContextAttachmentKind.TOKEN_BUDGET_REMINDER)
                if self.dependencies.token_budget is None:
                    host.context_attachments.remove(token_budget_id)
                else:
                    host.context_attachments.upsert(
                        token_budget_reminder_attachment(
                            self.dependencies.token_budget,
                            host._token_total,
                        ))

            diff = host.context_attachments.diff(previous)
            host.last_attachment_diff = diff
            return diff


        def sync_mode_permission_contract(self) -> None:
            """Refresh L5 from the same live boundary used to execute tools."""
            host = self.host
            item_id = attachment_id(
                ContextAttachmentKind.MODE_PERMISSION_CONTRACT)
            try:
                context = host._turn_tool_context
                contract = build_mode_permission_contract(
                    context.runtime,
                    host._current_tool_pool().exposure_snapshot(),
                    sandbox=context.sandbox,
                    sandbox_enabled=context.sandbox_enabled,
                    policy=self.dependencies.policy,
                    subagent_definition=getattr(
                        host, "subagent_definition_name", ""),
                )
            except Exception:
                host.last_mode_permission_contract = None
                host.context_attachments.remove(item_id)
                return
            host.last_mode_permission_contract = contract
            host.context_attachments.upsert(
                mode_permission_contract_attachment(contract))
            host.context_attachments.remove(
                attachment_id(ContextAttachmentKind.MODE_REMINDER))


        def _sync_catalog_attachment(
            self,
            kind: ContextAttachmentKind,
            manager: object | None,
            builder: Callable[..., Optional[ContextAttachment]],
            **builder_kwargs: object,
        ) -> None:
            host = self.host
            item_id = attachment_id(kind)
            if manager is None:
                host.context_attachments.remove(item_id)
                return
            try:
                item = builder(
                    manager,
                    host.context_attachments.get(item_id),
                    **builder_kwargs,
                )
            except Exception:
                return
            if item is None:
                host.context_attachments.remove(item_id)
            else:
                host.context_attachments.upsert(item)
