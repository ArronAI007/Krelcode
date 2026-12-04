"""AG-UI event mapping and A2UI action adaptation for Krelcode Channels."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Mapping, Optional

from ..contracts.a2ui import A2UI_BASIC_CATALOG_ID, A2UI_VERSION, A2UIAction
from ..contracts.agui import (
    AGUI_CUSTOM,
    AGUI_RUN_ERROR,
    AGUI_RUN_FINISHED,
    AGUI_RUN_STARTED,
    AGUI_STATE_SNAPSHOT,
    AGUI_STEP_FINISHED,
    AGUI_STEP_STARTED,
    AGUI_TEXT_MESSAGE_CONTENT,
    AGUI_TEXT_MESSAGE_END,
    AGUI_TEXT_MESSAGE_START,
    AGUI_TOOL_CALL_ARGS,
    AGUI_TOOL_CALL_END,
    AGUI_TOOL_CALL_START,
    AGUIEvent,
    AGUIRunInput,
)
from krelcode.contracts.agui_derivation import agui_event
from ..contracts.channel import (
    ChannelBinding,
    ChannelCapabilities,
    ChannelControlAction,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelThreadRef,
)
from .view_policy import EventDetail, EventViewPolicy, viewer_from_binding
from ..core.events import (
    AcceptanceEvaluated,
    ActionInterrupted,
    ApprovalRequested,
    ApprovalResolved,
    ArtifactLifecycleChanged,
    ErrorClassified,
    ErrorOccurred,
    InterruptAcknowledged,
    InterruptRequested,
    LLMResponseReceived,
    LLMStreamDelta,
    PlanUpdated,
    ProgressUpdated,
    RunCancelled,
    RunFailed,
    RunFinished,
    RunStarted,
    SideEffectConfirmationRequired,
    StepStarted,
    TaskStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
    ToolProgress,
    UsageUpdated,
    UserInputRequested,
    UserInputResolved,
)
from ..core.redact import SecretRedactor
from ..core.session_events import SessionEvent
from .a2ui import A2UIEventRenderer
from .delivery_policy import EventDeliveryPolicy
from .agui_mapping_helpers import state_for_event

AGUI_CHANNEL_ID = "agui"


@dataclass(frozen=True)
class AGUIRunRequest:
    input: AGUIRunInput

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "AGUIRunRequest":
        return cls(AGUIRunInput.from_mapping(raw))

    def to_channel_event(self) -> ChannelInputEvent:
        forwarded = dict(self.input.forwarded_props)
        action = forwarded.get("action")
        action_map = action if isinstance(action, Mapping) else {}
        kind = _input_kind(action_map, forwarded)
        text = self.input.latest_user_text
        request_id = str(
            action_map.get("requestId")
            or forwarded.get("requestId")
            or "")
        decision = str(
            action_map.get("decision")
            or forwarded.get("decision")
            or "")
        control_raw = (
            action_map.get("control")
            or forwarded.get("control")
            or "")
        control = (
            ChannelControlAction(str(control_raw))
            if control_raw else None
        )
        user_id = str(
            forwarded.get("userId")
            or forwarded.get("principalId")
            or "anonymous")
        tenant_id = str(forwarded.get("tenantId") or "local")
        return ChannelInputEvent(
            thread=ChannelThreadRef(AGUI_CHANNEL_ID, self.input.thread_id),
            sender=ChannelIdentity(
                AGUI_CHANNEL_ID,
                user_id,
                tenant_id=tenant_id,
            ),
            kind=kind,
            text=text,
            request_id=request_id,
            decision=decision,
            control=control,
            event_id=f"agui:{self.input.run_id}",
            idempotency_key=f"agui:{self.input.run_id}",
            metadata={
                "run_id": self.input.run_id,
                "thread_id": self.input.thread_id,
                "after_sequence": self.input.after_sequence,
                "forwarded_props": forwarded,
                "state": dict(self.input.state),
                "context": [dict(item) for item in self.input.context],
                "tools": [dict(item) for item in self.input.tools],
                "viewer_roles": list(self.input.viewer_roles),
                "detail_level": self.input.detail_level,
            },
        )

    @property
    def after_sequence(self) -> int:
        return self.input.after_sequence

    @property
    def resume_task_id(self) -> str:
        return self.input.resume_task_id

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(
            supports_threads=True,
            supports_cards=True,
            supports_buttons=True,
            supports_markdown=True,
            supports_attachments=False,
            supports_artifacts=True,
            supports_streaming_edit=True,
            max_text_chars=200_000,
            metadata={
                "viewer_roles": list(self.input.viewer_roles),
                "detail_level": self.input.detail_level,
            },
        )


def a2ui_action_event(action: A2UIAction) -> ChannelInputEvent:
    context = dict(action.context)
    kind_text = str(context.get("kind") or "").strip().lower()
    if kind_text == "approval":
        kind = ChannelInputKind.APPROVAL
    elif kind_text == "user_input":
        kind = ChannelInputKind.USER_INPUT
    elif kind_text == "control":
        kind = ChannelInputKind.CONTROL
    else:
        kind = ChannelInputKind.USER_INPUT
    value = context.get("value")
    if value is None:
        value = context.get("text")
    if value is None:
        value = context.get("decision")
    if value is None:
        value = action.name
    source = (
        f"{action.surface_id}:{action.source_component_id}:"
        f"{action.timestamp}:{action.name}"
    )
    return ChannelInputEvent(
        thread=ChannelThreadRef(AGUI_CHANNEL_ID, action.thread_id),
        sender=ChannelIdentity(
            AGUI_CHANNEL_ID,
            action.user_id or "anonymous",
            tenant_id=action.tenant_id or "local",
        ),
        kind=kind,
        text=str(value),
        request_id=str(
            context.get("requestId")
            or context.get("request_id")
            or ""),
        decision=str(context.get("decision") or ""),
        control=(
            ChannelControlAction(str(context["control"]))
            if context.get("control") else None
        ),
        event_id=f"agui-action:{_stable_text(source)}",
        idempotency_key=f"agui-action:{_stable_text(source)}",
        metadata={
            "surface_id": action.surface_id,
            "source_component_id": action.source_component_id,
            "context": context,
            "action": action.name,
        },
    )


class AGUIEventMapper:
    """Map one durable SessionEvent to AG-UI stream events."""

    def __init__(
        self,
        *,
        thread_id: str,
        run_id: str,
        a2ui: Optional[A2UIEventRenderer] = None,
        redactor: Optional[SecretRedactor] = None,
        delivery_policy: Optional[EventDeliveryPolicy] = None,
    ) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self.a2ui = a2ui or A2UIEventRenderer()
        self.redactor = redactor
        self._message_id = f"assistant-{run_id}"
        self._message_open = False
        self._streamed_text = False
        self._step_id = ""
        self._terminal_emitted = False
        self.view_policy = EventViewPolicy()
        self.delivery_policy = delivery_policy or EventDeliveryPolicy()

    @property
    def terminal_emitted(self) -> bool:
        return self._terminal_emitted

    def map(
        self,
        binding: ChannelBinding,
        event: SessionEvent,
    ) -> tuple[AGUIEvent, ...]:
        common = {
            "threadId": self.thread_id,
            "runId": self.run_id,
            "taskId": event.task_id,
            "eventId": _event_id(event),
            "cursor": f"{event.task_id or event.turn_id}:{event.sequence}",
        }
        events: list[AGUIEvent] = []
        item = event.event
        viewer = viewer_from_binding(binding)
        decision = self.view_policy.decide(event, viewer)
        if not decision.deliver:
            return ()
        delivery = self.delivery_policy.decide(
            event,
            viewer,
            subscriber_key=(
                f"{binding.principal.principal_id}:{binding.thread.key}"),
        )
        if not delivery.deliver:
            return ()
        coalesced = (
            [agui_event(
                AGUI_CUSTOM,
                event_id=f"{common['eventId']}:coalesced",
                cursor=str(common["cursor"]),
                name="krelcode.coalesced",
                value={
                    "droppedCount": delivery.dropped_count,
                    "eventClass": delivery.event_class.value,
                },
                **_event_payload(common),
            )]
            if delivery.dropped_count else []
        )
        if (
            decision.detail is EventDetail.SUMMARY
            and isinstance(item, (
                ToolCallStarted,
                ToolProgress,
                ToolCallCompleted,
            ))
        ):
            return tuple([
                *coalesced,
                self._summary_progress("工具执行状态已更新", common),
            ])
        if isinstance(item, RunStarted):
            events.append(agui_event(
                AGUI_RUN_STARTED,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                threadId=self.thread_id,
                runId=self.run_id,
                taskId=event.task_id,
            ))
            events.extend(self._snapshot(
                event, {"status": "running"}, **common))
        elif isinstance(item, StepStarted):
            self._close_step(events, event)
            self._step_id = f"step-{event.sequence}"
            events.append(agui_event(
                AGUI_STEP_STARTED,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                stepId=self._step_id,
                stepName=f"step-{item.step}",
                **_event_payload(common),
            ))
        elif isinstance(item, LLMStreamDelta):
            events.extend(self._text_delta(item.text, common))
        elif isinstance(item, LLMResponseReceived):
            text = item.message.content or ""
            if text and not self._streamed_text:
                events.extend(self._text_delta(text, common))
        elif isinstance(item, ToolCallStarted):
            events.append(agui_event(
                AGUI_TOOL_CALL_START,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                toolCallId=item.tool_call.id,
                toolCallName=item.tool_call.name,
                parentMessageId=self._message_id,
                **_event_payload(common),
            ))
            events.append(agui_event(
                AGUI_TOOL_CALL_ARGS,
                event_id=f"{common['eventId']}:args",
                cursor=str(common["cursor"]),
                toolCallId=item.tool_call.id,
                delta=json.dumps(
                    item.tool_call.arguments,
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                **_event_payload(common),
            ))
        elif isinstance(item, ToolProgress):
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.tool_progress",
                value={
                    "toolCallId": item.tool_call_id,
                    "toolName": item.tool_name,
                    "message": self._redact(item.message),
                },
                **_event_payload(common),
            ))
        elif isinstance(item, ToolCallCompleted):
            events.append(agui_event(
                AGUI_TOOL_CALL_END,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                toolCallId=item.tool_call.id,
                **_event_payload(common),
            ))
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=f"{common['eventId']}:result",
                cursor=str(common["cursor"]),
                name="krelcode.tool_result",
                value={
                    "toolCallId": item.tool_call.id,
                    "isError": item.is_error,
                    "content": self._redact(item.content),
                },
                **_event_payload(common),
            ))
        elif isinstance(item, (
            ProgressUpdated,
            PlanUpdated,
            TaskStateChanged,
            ApprovalResolved,
            UserInputResolved,
        )):
            state = state_for_event(event)
            events.extend(self._snapshot(event, state, **common))
        elif isinstance(item, ApprovalRequested):
            state = state_for_event(event, status="waiting_approval")
            events.extend(self._snapshot(event, state, **common))
            if decision.detail is EventDetail.FULL:
                events.extend(self._a2ui(binding, event, common))
        elif isinstance(item, UserInputRequested):
            state = state_for_event(event, status="waiting_input")
            events.extend(self._snapshot(event, state, **common))
            if decision.detail is EventDetail.FULL:
                events.extend(self._a2ui(binding, event, common))
        elif isinstance(item, SideEffectConfirmationRequired):
            if decision.detail is EventDetail.FULL:
                events.extend(self._a2ui(binding, event, common))
            else:
                events.append(self._summary_progress(
                    "任务等待副作用确认", common))
        elif isinstance(item, ArtifactLifecycleChanged):
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.artifact",
                value={
                    "artifactId": item.artifact_id,
                    "status": item.status,
                    "uri": item.uri,
                    "mediaType": item.media_type,
                    "version": item.version,
                    "digest": item.digest,
                },
                **_event_payload(common),
            ))
            events.extend(self._a2ui(binding, event, common))
        elif isinstance(item, AcceptanceEvaluated):
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.acceptance",
                value=dict(item.acceptance),
                **_event_payload(common),
            ))
        elif isinstance(item, (
            InterruptRequested,
            InterruptAcknowledged,
        )):
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.interrupt",
                value={
                    "requestId": item.request_id,
                    "scope": item.scope,
                    "taskId": item.task_id,
                    "state": (
                        "accepted"
                        if isinstance(item, InterruptAcknowledged)
                        else "requested"
                    ),
                },
                **_event_payload(common),
            ))
            events.extend(self._snapshot(
                event, state_for_event(event), **common))
        elif isinstance(item, ActionInterrupted):
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.control",
                value={
                    "requestId": item.request_id,
                    "actionId": item.action_id,
                    "taskPreserved": item.task_preserved,
                    "state": "action_stopped",
                },
                **_event_payload(common),
            ))
        elif isinstance(item, UsageUpdated):
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.usage",
                value=dict(item.usage),
                **_event_payload(common),
            ))
        elif isinstance(item, RunFinished):
            events.extend(self._finish_text(item.final_text, common))
            events.extend(self._a2ui(binding, event, common))
            self._close_step(events, event)
            self._terminal_emitted = True
            events.append(agui_event(
                AGUI_RUN_FINISHED,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                threadId=self.thread_id,
                runId=self.run_id,
                taskId=event.task_id,
                outcome="success",
            ))
        elif isinstance(item, RunFailed):
            events.extend(self._finish_text("", common, force_close=True))
            message = (
                self._redact(item.detail or item.reason)
                if decision.detail is EventDetail.FULL
                else "任务执行失败"
            )
            events.extend(self._a2ui(binding, event, common))
            self._close_step(events, event)
            self._terminal_emitted = True
            events.append(agui_event(
                AGUI_RUN_ERROR,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                threadId=self.thread_id,
                runId=self.run_id,
                taskId=event.task_id,
                message=message,
                code=item.termination or "run_failed",
            ))
        elif isinstance(item, RunCancelled):
            events.extend(self._finish_text("", common, force_close=True))
            events.extend(self._a2ui(binding, event, common))
            self._close_step(events, event)
            self._terminal_emitted = True
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=f"{common['eventId']}:control",
                cursor=str(common["cursor"]),
                name="krelcode.control",
                value={
                    "state": "cancelled",
                    "reason": self._redact(item.reason),
                },
                **_event_payload(common),
            ))
            events.append(agui_event(
                AGUI_RUN_FINISHED,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                threadId=self.thread_id,
                runId=self.run_id,
                taskId=event.task_id,
                outcome="cancelled",
                message=self._redact(item.reason),
            ))
        elif isinstance(item, (ErrorClassified, ErrorOccurred)):
            message = "任务执行错误"
            if decision.detail is EventDetail.FULL:
                message = (
                    item.message if isinstance(item, ErrorClassified)
                    else item.error
                )
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.error",
                value={"message": self._redact(message)},
                **_event_payload(common),
            ))
        elif viewer.can_debug:
            events.append(agui_event(
                AGUI_CUSTOM,
                event_id=str(common["eventId"]),
                cursor=str(common["cursor"]),
                name="krelcode.debug",
                value={
                    "eventType": event.event_type,
                    "payload": self._redact(repr(item)),
                },
                **_event_payload(common),
            ))
        return tuple([*coalesced, *events])

    def finish_stream(self) -> tuple[AGUIEvent, ...]:
        events: list[AGUIEvent] = []
        self._close_step(events, None)
        self._close_text(events)
        return tuple(events)

    def _text_delta(
        self,
        text: str,
        common: Mapping[str, object],
    ) -> list[AGUIEvent]:
        if not text:
            return []
        events: list[AGUIEvent] = []
        if not self._message_open:
            self._message_open = True
            events.append(agui_event(
                AGUI_TEXT_MESSAGE_START,
                event_id=f"{common['eventId']}:start",
                cursor=str(common["cursor"]),
                messageId=self._message_id,
                role="assistant",
                **_event_payload(common),
            ))
        self._streamed_text = True
        events.append(agui_event(
            AGUI_TEXT_MESSAGE_CONTENT,
            event_id=str(common["eventId"]),
            cursor=str(common["cursor"]),
            messageId=self._message_id,
            delta=self._redact(text),
            **_event_payload(common),
        ))
        return events

    def _finish_text(
        self,
        final_text: str,
        common: Mapping[str, object],
        *,
        force_close: bool = False,
    ) -> list[AGUIEvent]:
        events: list[AGUIEvent] = []
        if final_text and not self._streamed_text:
            events.extend(self._text_delta(final_text, common))
        if force_close or self._message_open:
            self._close_text(events)
        return events

    def _close_text(
        self,
        events: list[AGUIEvent],
    ) -> list[AGUIEvent]:
        if not self._message_open:
            return events
        self._message_open = False
        events.append(agui_event(
            AGUI_TEXT_MESSAGE_END,
            messageId=self._message_id,
        ))
        return events

    def _close_step(
        self,
        events: list[AGUIEvent],
        event: Optional[SessionEvent],
    ) -> None:
        if not self._step_id:
            return
        events.append(agui_event(
            AGUI_STEP_FINISHED,
            stepId=self._step_id,
            taskId=event.task_id if event is not None else "",
        ))
        self._step_id = ""

    def _snapshot(
        self,
        event: SessionEvent,
        state: Mapping[str, object],
        **common: object,
    ) -> list[AGUIEvent]:
        return [agui_event(
            AGUI_STATE_SNAPSHOT,
            event_id=f"{common['eventId']}:state",
            cursor=str(common["cursor"]),
            snapshot={
                "threadId": self.thread_id,
                "runId": self.run_id,
                "taskId": event.task_id,
                **dict(state),
            },
            **{
                key: value for key, value in common.items()
                if key not in {"eventId", "cursor"}
            },
        )]

    def _a2ui(
        self,
        binding: ChannelBinding,
        event: SessionEvent,
        common: Mapping[str, object],
    ) -> list[AGUIEvent]:
        messages = self.a2ui.render(binding, event)
        if not messages:
            return []
        safe = _redact_mapping(messages, self.redactor)
        safe_messages = (
            list(safe) if isinstance(safe, (list, tuple)) else [])
        return [agui_event(
            AGUI_CUSTOM,
            event_id=f"{common['eventId']}:a2ui",
            cursor=str(common["cursor"]),
            name="krelcode.a2ui",
            value={
                "version": A2UI_VERSION,
                "catalogId": A2UI_BASIC_CATALOG_ID,
                "messages": safe_messages,
            },
            **{
                key: value for key, value in common.items()
                if key not in {"eventId", "cursor"}
            },
        )]

    def _redact(self, value: object) -> str:
        text = str(value or "")
        return self.redactor.redact(text) if self.redactor else text

    def _summary_progress(
        self,
        message: str,
        common: Mapping[str, object],
    ) -> AGUIEvent:
        return agui_event(
            AGUI_CUSTOM,
            event_id=f"{common['eventId']}:summary",
            cursor=str(common["cursor"]),
            name="krelcode.progress",
            value={"message": message},
            **_event_payload(common),
        )


def _input_kind(
    action: Mapping[str, object],
    forwarded: Mapping[str, object],
) -> ChannelInputKind:
    kind = str(
        action.get("kind")
        or forwarded.get("kind")
        or "").strip().lower()
    if kind == "approval":
        return ChannelInputKind.APPROVAL
    if kind == "user_input":
        return ChannelInputKind.USER_INPUT
    if kind == "control" or forwarded.get("control"):
        return ChannelInputKind.CONTROL
    return ChannelInputKind.MESSAGE


def _event_id(event: SessionEvent) -> str:
    return f"{event.task_id or event.turn_id}:{event.sequence}"


def _event_payload(common: Mapping[str, object]) -> Mapping[str, object]:
    return {
        key: value for key, value in common.items()
        if key not in {"eventId", "cursor"}
    }


def _stable_text(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _redact_mapping(
    value: object,
    redactor: Optional[SecretRedactor],
) -> object:
    if redactor is None:
        return value
    if isinstance(value, Mapping):
        return {
            str(key): _redact_mapping(item, redactor)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_mapping(item, redactor) for item in value]
    if isinstance(value, str):
        return redactor.redact(value)
    return value


__all__ = [
    "AGUI_CHANNEL_ID",
    "AGUIEventMapper",
    "AGUIRunRequest",
    "a2ui_action_event",
]
