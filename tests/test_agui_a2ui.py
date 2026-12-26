"""AG-UI streaming and A2UI trusted rendering integration."""

from __future__ import annotations

import asyncio
import json
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Sequence

import pytest

from krelcode.interfaces.channel.a2ui import A2UICatalogError, A2UIEventRenderer, TrustedA2UICatalog
from krelcode.interfaces.channel.agui import AGUIEventMapper, AGUIRunRequest
from krelcode.interfaces.channel.agui_gateway import AGUIGateway, AGUIGatewayConfig, build_agui_gateway
from krelcode.interfaces.channel.delivery_policy import EventDeliveryClass, EventDeliveryPolicy
from krelcode.interfaces.channel.render import ChannelEventRenderer
from krelcode.interfaces.channel.view_policy import EventDetail, EventViewPolicy
from krelcode.contracts.a2ui import A2UIAction, A2UIComponent, A2UISurface
from krelcode.contracts.agui import AGUIRunInput
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.channel import (
    ChannelBinding,
    ChannelCapabilities,
    ChannelControlAction,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelThreadRef,
)
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.contracts.viewer import DetailLevel, ViewerContext, ViewerRole
from krelcode.core.events import (
    ActionInterrupted,
    ApprovalRequested,
    InterruptAcknowledged,
    ProgressUpdated,
    RunCancelled,
    RunFinished,
    RunStarted,
    ToolCallStarted,
    UserInputRequested,
)
from krelcode.core.messages import ToolCall
from krelcode.core.session_events import SessionEvent


class FakeTaskPort:
    def __init__(self) -> None:
        self.submissions: list[tuple[str, ApplicationRequest]] = []
        self.steers: list[tuple[str, str]] = []
        self.approvals: list[tuple[str, str, str]] = []
        self.user_inputs: list[tuple[str, str, str, str]] = []
        self.controls: list[tuple[str, str]] = []
        self.records: list[Mapping[str, object]] = []
        self.status = "running"
        self.latest_sequence = 0

    async def submit(
        self,
        request: ApplicationRequest,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> tuple[str, str]:
        del binding
        self.submissions.append((request.goal, request))
        return f"task-{len(self.submissions)}", str(event.thread.key)

    async def steer(
        self,
        task_id: str,
        text: str,
        *,
        images: Sequence[object] = (),
    ) -> None:
        del images
        self.steers.append((task_id, text))

    async def control(
        self,
        task_id: str,
        action: ChannelControlAction | str,
    ) -> bool:
        self.controls.append((
            task_id,
            action.value if isinstance(action, ChannelControlAction) else str(action),
        ))
        return True

    async def resolve_approval(
        self,
        task_id: str,
        request_id: str,
        decision: str,
    ) -> bool:
        self.approvals.append((task_id, request_id, decision))
        return True

    async def resolve_user_input(
        self,
        task_id: str,
        request_id: str,
        content: str,
        *,
        action: str = "submit",
    ) -> bool:
        self.user_inputs.append((task_id, request_id, content, action))
        return True

    async def events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]:
        del task_id, limit
        return [
            item for item in self.records
            if int(item.get("sequence") or 0) > after_sequence
        ]

    async def inspect(self, task_id: str) -> Mapping[str, object]:
        del task_id
        return {
            "task_id": "task-1",
            "status": self.status,
            "event_cursor": {"sequence": self.latest_sequence},
        }


def binding() -> ChannelBinding:
    return ChannelBinding(
        thread=ChannelThreadRef("agui", "thread-1"),
        principal=RuntimeIdentity("user-1", "tenant-1"),
        session_id="agui:thread-1",
        active_task_id="task-1",
        capabilities=ChannelCapabilities(
            supports_cards=True,
            supports_buttons=True,
        ),
    )


def session_event(
    event: object,
    *,
    sequence: int = 1,
) -> SessionEvent:
    return SessionEvent(
        turn_id="turn-1",
        sequence=sequence,
        event=event,  # type: ignore[arg-type]
        session_id="session-1",
        task_id="task-1",
    )


def record(
    event_type: str,
    payload: Mapping[str, object],
    *,
    sequence: int,
) -> dict[str, object]:
    return {
        "task_id": "task-1",
        "sequence": sequence,
        "event_type": event_type,
        "timestamp": 1.0,
        "payload": {
            "session_id": "session-1",
            "session_event": dict(payload),
        },
    }


def run_body(
    *,
    thread_id: str = "thread-1",
    run_id: str = "run-1",
    text: str = "检查仓库",
    after_sequence: int = 0,
    task_id: str = "",
    resume_mode: str = "auto",
    roles: Sequence[str] = ("owner",),
    detail_level: str = "business",
) -> dict[str, object]:
    return {
        "threadId": thread_id,
        "runId": run_id,
        "messages": [{
            "id": "msg-1",
            "role": "user",
            "content": [{"type": "text", "text": text}],
        }],
        "state": {
            "afterSequence": after_sequence,
            **({"taskId": task_id} if task_id else {}),
            "resumeMode": resume_mode,
        },
        "tools": [],
        "context": [],
        "forwardedProps": {
            "userId": "user-1",
            "tenantId": "tenant-1",
            "roles": list(roles),
            "detailLevel": detail_level,
            "afterSequence": after_sequence,
            **({"taskId": task_id} if task_id else {}),
            "resumeMode": resume_mode,
        },
    }


def test_agui_run_input_and_a2ui_action_contracts() -> None:
    request = AGUIRunInput.from_mapping(run_body(text="读取 README"))
    action = A2UIAction.from_mapping({
        "threadId": "thread-1",
        "userId": "user-1",
        "tenantId": "tenant-1",
        "action": {
            "name": "submit",
            "surfaceId": "approval-1",
            "sourceComponentId": "allow",
            "timestamp": 10,
            "context": {
                "kind": "approval",
                "requestId": "approval-1",
                "decision": "allow",
            },
        },
    })

    assert request.latest_user_text == "读取 README"
    assert request.thread_id == "thread-1"
    assert action.thread_id == "thread-1"
    assert action.context["decision"] == "allow"


def test_viewer_policy_separates_operator_and_observer_detail() -> None:
    policy = EventViewPolicy()
    tool_event = session_event(ToolCallStarted(
        ToolCall("tool-1", "run_command", {"command": "secret"})))
    approval_event = session_event(ApprovalRequested(
        tool_call=ToolCall("tool-2", "write_file", {}),
        reason="write production",
        request_id="approval-1",
    ), sequence=2)
    observer = ViewerContext(
        "user-1",
        "tenant-1",
        roles=(ViewerRole.OBSERVER,),
        detail_level=DetailLevel.BUSINESS,
    )
    operator = ViewerContext(
        "operator-1",
        "tenant-1",
        roles=(ViewerRole.OPERATOR,),
        detail_level=DetailLevel.DEBUG,
    )

    observer_tool = policy.decide(tool_event, observer)
    observer_approval = policy.decide(approval_event, observer)
    observer_progress = policy.decide(
        session_event(ProgressUpdated(stage="running"), sequence=3),
        observer,
    )
    operator_tool = policy.decide(tool_event, operator)

    assert not observer_tool.deliver
    assert observer_approval.detail is EventDetail.SUMMARY
    assert not observer_progress.deliver
    assert operator_tool.detail is EventDetail.FULL

    binding_value = replace(binding(), capabilities=ChannelCapabilities(
        supports_cards=True,
        supports_buttons=True,
        metadata={"viewer_roles": ["observer"]},
    ))
    observer_render = ChannelEventRenderer().render(
        binding_value, approval_event)
    assert observer_render is not None
    assert "request_id" not in observer_render.payload
    observer_events = AGUIEventMapper(
        thread_id="thread-1",
        run_id="run-observer",
    ).map(binding_value, approval_event)
    assert [item.type for item in observer_events] == ["STATE_SNAPSHOT"]


def test_delivery_policy_coalesces_only_lossy_events() -> None:
    now = [0.0]
    policy = EventDeliveryPolicy(
        progress_interval_seconds=1.0,
        clock=lambda: now[0],
    )
    viewer = ViewerContext("user-1", "tenant-1")
    first = session_event(ProgressUpdated(stage="running"), sequence=1)
    second = session_event(ProgressUpdated(stage="running"), sequence=2)
    critical = session_event(RunFinished("done", "turn-1"), sequence=3)

    assert policy.decide(
        first, viewer, subscriber_key="s").event_class is EventDeliveryClass.COALESCED
    now[0] = 0.2
    coalesced = policy.decide(first, viewer, subscriber_key="s")
    assert not coalesced.deliver
    now[0] = 0.3
    assert not policy.decide(
        second, viewer, subscriber_key="s").deliver
    terminal = policy.decide(critical, viewer, subscriber_key="s")
    assert terminal.deliver
    assert terminal.event_class is EventDeliveryClass.CRITICAL
    assert terminal.dropped_count == 2


def test_agui_mapper_marks_coalesced_events() -> None:
    now = [0.0]
    mapper = AGUIEventMapper(
        thread_id="thread-1",
        run_id="run-coalesce",
        delivery_policy=EventDeliveryPolicy(
            progress_interval_seconds=1.0,
            clock=lambda: now[0],
        ),
    )
    binding_value = binding()
    mapper.map(binding_value, session_event(
        ProgressUpdated(stage="running"), sequence=1))
    now[0] = 0.1
    suppressed = mapper.map(binding_value, session_event(
        ProgressUpdated(stage="running"), sequence=2))
    now[0] = 0.2
    terminal = mapper.map(binding_value, session_event(
        RunFinished("done", "turn-1"), sequence=3))

    assert suppressed == ()
    coalesced = [
        item.to_dict()["value"]
        for item in terminal
        if item.to_dict().get("name") == "krelcode.coalesced"
    ]
    assert coalesced[0]["droppedCount"] == 1


def test_a2ui_catalog_rejects_untrusted_components_and_scripts() -> None:
    catalog = TrustedA2UICatalog()
    unknown = A2UISurface(
        "surface-1",
        "root",
        (A2UIComponent("root", "IFrame", {"src": "https://example.com"}),),
    )
    injected = A2UISurface(
        "surface-2",
        "root",
        (A2UIComponent("root", "Text", {
            "text": "hello",
            "html": "<script>alert(1)</script>",
        }),),
    )

    with pytest.raises(A2UICatalogError, match="未受信"):
        catalog.validate_surface(unknown)
    with pytest.raises(A2UICatalogError, match="禁止属性"):
        catalog.validate_surface(injected)


def test_a2ui_renderer_builds_approval_and_input_forms() -> None:
    renderer = A2UIEventRenderer()
    approval = renderer.render(binding(), session_event(
        ApprovalRequested(
            tool_call=ToolCall("tool-1", "run_command", {"command": "rm -rf"}),
            reason="high risk",
            request_id="approval-1",
        ),
    ))
    user_input = renderer.render(binding(), session_event(
        UserInputRequested(
            request_id="input-1",
            prompt="选择目标环境",
            options=("staging", "production"),
            allow_free_text=False,
        ),
        sequence=2,
    ))

    assert approval[0]["createSurface"]["catalogId"] == "krelcode.basic.v1"
    approval_components = approval[1]["updateComponents"]["components"]
    assert {item["component"] for item in approval_components} >= {
        "Card", "Row", "Button",
    }
    input_components = user_input[1]["updateComponents"]["components"]
    assert any(item["component"] == "ChoicePicker" for item in input_components)


def test_agui_mapper_emits_lifecycle_text_and_a2ui_custom_events() -> None:
    mapper = AGUIEventMapper(thread_id="thread-1", run_id="run-1")
    binding_value = binding()
    events = list(mapper.map(
        binding_value,
        session_event(RunStarted(
            "检查仓库",
            turn_id="turn-1",
            session_id="session-1",
            task_id="task-1",
        )),
    ))
    events.extend(mapper.map(
        binding_value,
        session_event(
            ApprovalRequested(
                tool_call=ToolCall("tool-1", "write_file", {}),
                reason="write file",
                request_id="approval-1",
            ),
            sequence=2,
        ),
    ))
    events.extend(mapper.map(
        binding_value,
        session_event(
            RunFinished("done", "turn-1"),
            sequence=3,
        ),
    ))
    types = [event.type for event in events]

    assert types[0] == "RUN_STARTED"
    assert "STATE_SNAPSHOT" in types
    assert "CUSTOM" in types
    assert "TEXT_MESSAGE_CONTENT" in types
    assert types[-1] == "RUN_FINISHED"
    assert mapper.terminal_emitted


def test_agui_mapper_distinguishes_control_ack_and_action_stop() -> None:
    mapper = AGUIEventMapper(thread_id="thread-1", run_id="run-control")
    binding_value = binding()
    acknowledged = mapper.map(binding_value, session_event(
        InterruptAcknowledged(
            request_id="interrupt-1",
            task_id="task-1",
            task_preserved=True,
        ),
        sequence=1,
    ))
    stopped = mapper.map(binding_value, session_event(
        ActionInterrupted(
            action_id="action-1",
            request_id="interrupt-1",
            reason="stopped",
        ),
        sequence=2,
    ))
    cancelled = mapper.map(binding_value, session_event(
        RunCancelled("cancelled", "turn-1"),
        sequence=3,
    ))
    control_values = [
        item.to_dict()["value"]
        for item in acknowledged
        if item.type == "CUSTOM"
    ]
    stop_values = [
        item.to_dict()["value"]
        for item in stopped
        if item.type == "CUSTOM"
    ]
    cancel_values = [
        item.to_dict()["value"]
        for item in cancelled
        if item.type == "CUSTOM"
    ]

    assert control_values[0]["state"] == "accepted"
    assert stop_values[0]["state"] == "action_stopped"
    assert cancel_values[-1]["state"] == "cancelled"
    assert cancelled[-1].type == "RUN_FINISHED"


def test_agui_server_role_mapping_prevents_client_privilege_escalation(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    gateway = build_agui_gateway(
        AGUIGatewayConfig(
            workspace=tmp_path,
            port=0,
            viewer_role_map={"user-1": ("observer",)},
            viewer_detail_map={"user-1": "business"},
        ),
        tasks,
    )

    async def scenario() -> None:
        await gateway.begin_run(AGUIRunRequest.from_mapping(
            run_body(roles=("operator",), detail_level="debug")))
        binding_value = gateway.bindings.get(
            ChannelThreadRef("agui", "thread-1"))
        assert binding_value is not None
        assert binding_value.capabilities.metadata["viewer_roles"] == [
            "observer"]
        assert binding_value.capabilities.metadata["detail_level"] == "business"

    asyncio.run(scenario())


def test_agui_gateway_routes_a2ui_approval_and_user_input(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    gateway = build_agui_gateway(
        AGUIGatewayConfig(workspace=tmp_path, port=0),
        tasks,
    )
    tasks.records = [
        record(
            "ApprovalRequested",
            {
                "tool_call": {
                    "id": "tool-1",
                    "name": "write_file",
                    "arguments": {},
                },
                "reason": "write file",
                "request_id": "approval-1",
            },
            sequence=1,
        ),
        record(
            "UserInputRequested",
            {
                "request_id": "input-1",
                "prompt": "target",
                "options": ["staging", "production"],
                "allow_free_text": False,
            },
            sequence=2,
        ),
    ]

    async def scenario() -> None:
        handle = await gateway.begin_run(
            AGUIRunRequest.from_mapping(run_body()))
        gateway.record_cursor(handle, 2)
        handle = replace(handle, after_sequence=2)
        await gateway.reconcile_action_grants(handle)
        await gateway.handle_action(A2UIAction(
            name="submit",
            surface_id="approval-approval-1",
            source_component_id="allow",
            thread_id="thread-1",
            user_id="user-1",
            tenant_id="tenant-1",
            context={
                "kind": "approval",
                "requestId": "approval-1",
                "decision": "allow",
            },
        ))
        await gateway.handle_action(A2UIAction(
            name="submit",
            surface_id="input-input-1",
            source_component_id="submit",
            thread_id="thread-1",
            user_id="user-1",
            tenant_id="tenant-1",
            context={
                "kind": "user_input",
                "requestId": "input-1",
                "value": "production",
            },
        ))
        assert handle.task_id == "task-1"

    asyncio.run(scenario())

    assert [item[0] for item in tasks.submissions] == ["检查仓库"]
    assert tasks.approvals == [("task-1", "approval-1", "allow")]
    assert tasks.user_inputs == [
        ("task-1", "input-1", "production", "submit")]


def test_agui_rejects_unissued_or_forged_a2ui_action(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    gateway = build_agui_gateway(
        AGUIGatewayConfig(workspace=tmp_path, port=0),
        tasks,
    )

    async def scenario() -> None:
        await gateway.begin_run(AGUIRunRequest.from_mapping(run_body()))
        with pytest.raises(PermissionError, match="Grant"):
            await gateway.handle_action(A2UIAction(
                name="submit",
                surface_id="approval-forged",
                source_component_id="allow",
                thread_id="thread-1",
                user_id="user-1",
                tenant_id="tenant-1",
                context={
                    "kind": "approval",
                    "requestId": "approval-1",
                    "decision": "allow",
                },
            ))

    asyncio.run(scenario())
    assert tasks.approvals == []


def test_agui_cursor_resumes_only_matching_task(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    gateway = build_agui_gateway(
        AGUIGatewayConfig(workspace=tmp_path, port=0),
        tasks,
    )

    async def scenario() -> None:
        first = await gateway.begin_run(
            AGUIRunRequest.from_mapping(run_body()))
        gateway.record_cursor(first, 7)
        resumed = await gateway.begin_run(
            AGUIRunRequest.from_mapping(run_body(
                run_id="run-2",
                text="",
                after_sequence=9,
                task_id="task-1",
            )))
        assert tasks.steers == []
        assert len(tasks.submissions) == 1
        gateway.release_binding(resumed)
        fresh = await gateway.begin_run(
            AGUIRunRequest.from_mapping(run_body(
                run_id="run-3",
                after_sequence=99,
            )))

        assert resumed.task_id == "task-1"
        assert resumed.after_sequence == 9
        assert fresh.task_id == "task-2"
        assert fresh.after_sequence == 0

    asyncio.run(scenario())


def test_agui_acknowledged_cursor_drives_replay(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    gateway = build_agui_gateway(
        AGUIGatewayConfig(workspace=tmp_path, port=0),
        tasks,
    )

    async def scenario() -> None:
        handle = await gateway.begin_run(
            AGUIRunRequest.from_mapping(run_body()))
        gateway.record_cursor(handle, 5)
        ack = gateway.acknowledge_cursor(
            thread_id="thread-1",
            task_id="task-1",
            cursor=3,
            event_id="event-3",
            user_id="user-1",
        )
        resumed = await gateway.begin_run(
            AGUIRunRequest.from_mapping(run_body(
                run_id="run-2",
                text="",
                after_sequence=0,
                task_id="task-1",
            )))
        assert ack["acknowledgedCursor"] == 3
        assert resumed.after_sequence == 3
        with pytest.raises(ValueError, match="超过"):
            gateway.acknowledge_cursor(
                thread_id="thread-1",
                task_id="task-1",
                cursor=99,
                user_id="user-1",
            )

    asyncio.run(scenario())


def test_agui_snapshot_recovery_contains_pending_interactions(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    tasks.latest_sequence = 300
    tasks.records = [record(
        "ApprovalRequested",
        {
            "tool_call": {
                "id": "tool-1",
                "name": "write_file",
                "arguments": {},
            },
            "reason": "write file",
            "request_id": "approval-1",
        },
        sequence=1,
    )]
    gateway = build_agui_gateway(
        AGUIGatewayConfig(
            workspace=tmp_path,
            port=0,
            snapshot_threshold_events=100,
        ),
        tasks,
    )

    async def scenario() -> None:
        handle = await gateway.begin_run(
            AGUIRunRequest.from_mapping(run_body(
                run_id="snapshot-run",
                text="",
                task_id="task-1",
                after_sequence=1,
                resume_mode="snapshot",
            )))
        assert handle.snapshot_required
        snapshot = await gateway.recovery_snapshot(handle)
        assert snapshot.cursor == 300
        assert len(snapshot.pending_events) == 1
        assert isinstance(
            snapshot.pending_events[0].event, ApprovalRequested)

    asyncio.run(scenario())


def test_agui_control_returns_accepted_receipts(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    gateway = build_agui_gateway(
        AGUIGatewayConfig(workspace=tmp_path, port=0),
        tasks,
    )

    async def scenario() -> None:
        await gateway.begin_run(AGUIRunRequest.from_mapping(run_body()))
        cancel = await gateway.handle_control(
            thread_id="thread-1",
            task_id="task-1",
            action="cancel",
            request_id="control-1",
            user_id="user-1",
        )
        interrupt = await gateway.handle_control(
            thread_id="thread-1",
            task_id="task-1",
            action="interrupt_action",
            request_id="control-2",
            user_id="user-1",
        )
        assert cancel.accepted and cancel.status.value == "accepted"
        assert interrupt.accepted
        assert interrupt.status.value == "interrupting"

    asyncio.run(scenario())
    assert tasks.controls == [
        ("task-1", "cancel"),
        ("task-1", "interrupt_action"),
    ]


def test_agui_gateway_http_sse_and_a2ui_action(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    tasks.records = [
        record(
            "RunStarted",
            {
                "user_input": "检查仓库",
                "turn_id": "turn-1",
                "session_id": "session-1",
                "task_id": "task-1",
            },
            sequence=1,
        ),
        record(
            "ApprovalRequested",
            {
                "tool_call": {
                    "id": "tool-1",
                    "name": "write_file",
                    "arguments": {},
                },
                "reason": "write file",
                "request_id": "approval-1",
            },
            sequence=2,
        ),
        record(
            "RunFinished",
            {"final_text": "done", "turn_id": "turn-1"},
            sequence=3,
        ),
    ]
    tasks.status = "completed"
    gateway = build_agui_gateway(
        AGUIGatewayConfig(workspace=tmp_path, port=0),
        tasks,
    )

    async def scenario() -> None:
        try:
            await gateway.start()
        except PermissionError:
            pytest.skip("sandbox 不允许绑定 loopback HTTP 端口")
        try:
            payload = await asyncio.to_thread(
                _post_stream,
                f"http://127.0.0.1:{gateway.bound_port}/agui",
                run_body(),
            )
            health = await asyncio.to_thread(
                _get_json,
                f"http://127.0.0.1:{gateway.bound_port}/agui/healthz",
            )
            ack = await asyncio.to_thread(
                _post_json,
                f"http://127.0.0.1:{gateway.bound_port}/agui/ack",
                {
                    "threadId": "thread-1",
                    "taskId": "task-1",
                    "cursor": 3,
                    "eventId": "task-1:3",
                    "userId": "user-1",
                },
            )
        finally:
            await gateway.stop()
        types = [item["type"] for item in payload]
        assert types[0] == "RUN_STARTED"
        assert "STATE_SNAPSHOT" in types
        assert "CUSTOM" in types
        assert "RUN_FINISHED" in types
        assert types[-1] == "RUN_FINISHED"
        assert health["protocol"] == "AG-UI"
        assert health["a2ui_version"] == "v0.9"
        assert ack["acknowledgedCursor"] == 3

    asyncio.run(scenario())


def test_agui_http_snapshot_recovery(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    tasks.latest_sequence = 1
    tasks.status = "completed"
    tasks.records = [record(
        "RunFinished",
        {"final_text": "done", "turn_id": "turn-1"},
        sequence=1,
    )]
    gateway = build_agui_gateway(
        AGUIGatewayConfig(workspace=tmp_path, port=0),
        tasks,
    )

    async def scenario() -> None:
        try:
            await gateway.start()
        except PermissionError:
            pytest.skip("sandbox 不允许绑定 loopback HTTP 端口")
        try:
            events = await asyncio.to_thread(
                _post_stream,
                f"http://127.0.0.1:{gateway.bound_port}/agui",
                run_body(
                    run_id="snapshot-http",
                    text="",
                    task_id="task-1",
                    resume_mode="snapshot",
                ),
            )
        finally:
            await gateway.stop()
        assert any(item["type"] == "STATE_SNAPSHOT" for item in events)
        assert any(
            item.get("name") == "krelcode.recovery"
            for item in events
        )
        assert events[-1]["type"] == "RUN_FINISHED"

    asyncio.run(scenario())


def _post_stream(
    url: str,
    payload: Mapping[str, object],
) -> list[Mapping[str, object]]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        body = response.read().decode("utf-8")
    events = []
    for block in body.split("\n\n"):
        data = "\n".join(
            line[5:].strip()
            for line in block.splitlines()
            if line.startswith("data:")
        )
        if data:
            events.append(json.loads(data))
    return events


def _get_json(url: str) -> Mapping[str, object]:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def _post_json(
    url: str,
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))
