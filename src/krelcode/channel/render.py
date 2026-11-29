"""Capability-aware projection of semantic Harness events into Channels."""

from __future__ import annotations

from typing import Mapping

from ..contracts.channel import (
    ChannelBinding,
    ChannelOutputEvent,
    ChannelOutputKind,
)
from ..contracts.semantic_events import EventVisibility
from ..core.events import (
    ApprovalRequested,
    ApprovalResolved,
    ArtifactLifecycleChanged,
    ErrorClassified,
    ErrorOccurred,
    LLMStreamDelta,
    PlanUpdated,
    ProgressUpdated,
    RunCancelled,
    RunFailed,
    RunFinished,
    TaskStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
    ToolProgress,
    UsageUpdated,
    UserInputRequested,
)
from ..core.redact import SecretRedactor
from ..core.session_events import SessionEvent
from ..session.semantic_protocol import classify_event, stable_event_id
from .view_policy import EventDetail, EventViewPolicy, viewer_from_binding


class ChannelEventRenderer:
    """Convert one semantic SessionEvent into a bounded Channel message/card."""

    def __init__(
        self,
        *,
        redactor: SecretRedactor | None = None,
    ) -> None:
        self.redactor = redactor
        self.view_policy = EventViewPolicy()

    def render(
        self,
        binding: ChannelBinding,
        event: SessionEvent,
    ) -> ChannelOutputEvent | None:
        classification = classify_event(event.event)
        decision = self.view_policy.decide(
            event, viewer_from_binding(binding))
        if not decision.deliver:
            return None
        if classification.visibility in {
            EventVisibility.DEBUG,
            EventVisibility.INTERNAL,
        }:
            return None
        rendered = (
            self._render_summary(event, classification.category)
            if decision.detail is EventDetail.SUMMARY
            else self._render_payload(event)
        )
        if rendered is None:
            return None
        kind, text, payload = rendered
        if (
            kind in {ChannelOutputKind.APPROVAL, ChannelOutputKind.ARTIFACT}
            and binding.capabilities.supports_cards
        ):
            kind = ChannelOutputKind.CARD
        safe_text = self._text(
            text, max_chars=binding.capabilities.max_text_chars)
        return ChannelOutputEvent(
            thread=binding.thread,
            kind=kind,
            text=safe_text,
            category=classification.category,
            visibility=classification.visibility,
            event_id=stable_event_id(
                session_id=event.session_id,
                task_id=event.task_id,
                turn_id=event.turn_id,
                sequence=event.sequence,
                event_type=event.event_type,
            ),
            # Channel event IDs are not platform reply/message IDs.  Leaving
            # reply_to empty sends to the bound thread/chat instead of making
            # Feishu reply to a non-existent message.
            reply_to="",
            payload=self._redact_payload(payload),
        )

    def _render_summary(
        self,
        event: SessionEvent,
        category: object,
    ) -> tuple[ChannelOutputKind, str, Mapping[str, object]] | None:
        item = event.event
        if isinstance(item, (ApprovalRequested, UserInputRequested)):
            return ChannelOutputKind.STATE, "任务正在等待审批或用户输入", {
                "status": "waiting",
            }
        if isinstance(item, (
            ToolCallStarted,
            ToolProgress,
            ToolCallCompleted,
        )):
            return ChannelOutputKind.PROGRESS, "工具执行状态已更新", {
                "status": "running",
            }
        if isinstance(item, (ErrorClassified, ErrorOccurred, RunFailed)):
            return ChannelOutputKind.ERROR, "任务执行失败", {
                "status": "failed",
            }
        if isinstance(item, ProgressUpdated):
            return ChannelOutputKind.PROGRESS, (
                item.message or item.milestone or item.stage or "任务进行中"
            ), {"percent": item.percent}
        if isinstance(item, PlanUpdated):
            return ChannelOutputKind.PROGRESS, "执行计划已更新", {
                "status": "plan_updated",
            }
        if isinstance(item, TaskStateChanged):
            return ChannelOutputKind.STATE, (
                item.reason or f"任务状态：{item.state}"
            ), {"state": item.state, "wait_kind": item.wait_kind}
        if isinstance(item, RunFinished):
            return ChannelOutputKind.TEXT, item.final_text, {"final": True}
        return ChannelOutputKind.STATE, "任务状态已更新", {
            "category": str(category),
        }

    def _render_payload(
        self,
        event: SessionEvent,
    ) -> tuple[ChannelOutputKind, str, Mapping[str, object]] | None:
        item = event.event
        if isinstance(item, LLMStreamDelta):
            return ChannelOutputKind.TEXT, item.text, {"delta": True}
        if isinstance(item, RunFinished):
            return ChannelOutputKind.TEXT, item.final_text, {"final": True}
        if isinstance(item, ProgressUpdated):
            return ChannelOutputKind.PROGRESS, (
                item.message or item.milestone or item.stage
            ), {
                "stage": item.stage,
                "milestone": item.milestone,
                "completed": item.completed,
                "total": item.total,
                "percent": item.percent,
            }
        if isinstance(item, TaskStateChanged):
            return ChannelOutputKind.STATE, (
                item.reason or f"任务状态：{item.state}"
            ), {
                "task_id": item.task_id,
                "state": item.state,
                "previous_state": item.previous_state,
                "wait_kind": item.wait_kind,
                "resume_token": item.resume_token,
            }
        if isinstance(item, PlanUpdated):
            completed = sum(
                status == "completed" for status in item.statuses)
            return ChannelOutputKind.PROGRESS, (
                item.explanation
                or f"计划进度 {completed}/{len(item.items)}"
            ), {
                "items": list(item.items),
                "statuses": list(item.statuses),
                "active_index": item.active_index,
                "plan_control": dict(item.plan_control),
            }
        if isinstance(item, ToolCallStarted):
            return ChannelOutputKind.TOOL, (
                f"执行工具 {item.tool_call.name}"
            ), {
                "tool_name": item.tool_call.name,
                "tool_call_id": item.tool_call.id,
                "status": "started",
            }
        if isinstance(item, ToolProgress):
            return ChannelOutputKind.TOOL, item.message, {
                "tool_name": item.tool_name,
                "tool_call_id": item.tool_call_id,
                "status": "running",
            }
        if isinstance(item, ToolCallCompleted):
            return ChannelOutputKind.TOOL, (
                f"工具 {item.tool_call.name} "
                f"{'失败' if item.is_error else '完成'}"
            ), {
                "tool_name": item.tool_call.name,
                "tool_call_id": item.tool_call.id,
                "status": "failed" if item.is_error else "completed",
                "is_error": item.is_error,
                "diagnostics": dict(item.diagnostics),
            }
        if isinstance(item, ApprovalRequested):
            return ChannelOutputKind.APPROVAL, (
                f"需要审批：{item.reason}"
            ), {
                "request_id": item.request_id or item.tool_call.id,
                "tool_name": item.tool_call.name,
                "tool_call_id": item.tool_call.id,
                "reason": item.reason,
                "options": ["allow", "deny"],
                "approval_request": dict(item.approval_request),
            }
        if isinstance(item, ApprovalResolved):
            return ChannelOutputKind.APPROVAL, (
                f"审批结果：{item.decision}"
                + (f" · {item.reason}" if item.reason else "")
            ), {
                "request_id": item.request_id,
                "decision": item.decision,
                "scope": item.scope,
                "grant_id": item.grant_id,
            }
        if isinstance(item, UserInputRequested):
            return ChannelOutputKind.APPROVAL, item.prompt, {
                "kind": "user_input",
                "request_id": item.request_id,
                "options": list(item.options),
                "allow_free_text": item.allow_free_text,
            }
        if isinstance(item, ArtifactLifecycleChanged):
            return ChannelOutputKind.ARTIFACT, (
                item.summary or f"产物 {item.artifact_id} · {item.status}"
            ), {
                "artifact_id": item.artifact_id,
                "status": item.status,
                "uri": item.uri,
                "media_type": item.media_type,
                "version": item.version,
                "digest": item.digest,
                "size": item.size,
            }
        if isinstance(item, ErrorClassified):
            return ChannelOutputKind.ERROR, (
                f"[{item.category}/{item.code}] {item.message}"
            ), {
                "category": item.category,
                "code": item.code,
                "retryable": item.retryable,
                "requires_user": item.requires_user,
                "recovery_options": list(item.recovery_options),
            }
        if isinstance(item, ErrorOccurred):
            return ChannelOutputKind.ERROR, item.error, {
                "context": item.context,
            }
        if isinstance(item, RunFailed):
            return ChannelOutputKind.ERROR, (
                item.detail or item.reason
            ), {
                "termination": item.termination,
                "unfinished": dict(item.unfinished),
            }
        if isinstance(item, RunCancelled):
            return ChannelOutputKind.STATE, (
                item.reason or "任务已取消"
            ), {"state": "cancelled"}
        if isinstance(item, UsageUpdated):
            return ChannelOutputKind.USAGE, "", dict(item.usage)
        return None

    def _text(self, value: str, *, max_chars: int) -> str:
        text = self.redactor.redact(value) if self.redactor else value
        limit = max(1, int(max_chars))
        if len(text) <= limit:
            return text
        return text[:max(0, limit - 1)] + "…"

    def _redact_payload(
        self,
        payload: Mapping[str, object],
    ) -> Mapping[str, object]:
        if self.redactor is None:
            return payload
        return {
            str(key): self._redact_value(value)
            for key, value in payload.items()
        }

    def _redact_value(self, value: object) -> object:
        if isinstance(value, str):
            return self.redactor.redact(value) if self.redactor else value
        if isinstance(value, Mapping):
            return {
                str(key): self._redact_value(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple, set)):
            return [self._redact_value(item) for item in value]
        return value


__all__ = ["ChannelEventRenderer"]
