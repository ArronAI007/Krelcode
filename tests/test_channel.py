"""Channel identity, bindings, input routing and event rendering."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.channel.adapters import (
    repl_input_event,
    stream_json_input_event,
)
from krelcode.channel.audit import MemoryChannelAudit
from krelcode.channel.bindings import LocalChannelBindingStore
from krelcode.channel.identity import (
    ChannelIdentityRule,
    StaticChannelIdentityResolver,
)
from krelcode.channel.input import (
    ChannelInputNormalizer,
    ChannelInputRejected,
)
from krelcode.channel.render import ChannelEventRenderer
from krelcode.channel.runtime_adapter import AgentRuntimeChannelTaskPort
from krelcode.channel.service import ChannelService
from krelcode.contracts.channel import (
    ChannelBinding,
    ChannelCapabilities,
    ChannelControlAction,
    ChannelDeliveryReceipt,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelOutputKind,
    ChannelPolicy,
    ChannelThreadRef,
)
from krelcode.contracts.runtime import RuntimeIdentity
from krelcode.agent.loop import AgentLoop
from krelcode.agent.runtime import AgentRuntime
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.core.events import (
    ApprovalRequested,
    ArtifactLifecycleChanged,
    LLMThinkingDelta,
)
from krelcode.core.messages import ToolCall
from krelcode.core.redact import SecretRedactor
from krelcode.core.session_events import SessionEvent
from krelcode.session.input import InputAction, InputKind
from krelcode.session.stream_json import StreamControlMessage
from krelcode.llm.providers.mock import MockProvider
from krelcode.safety.policy import AllowAllPolicy
from krelcode.tools.base import ToolContext
from krelcode.tools.registry import ToolRegistry


class FakeTaskPort:
    def __init__(self) -> None:
        self.submissions = []
        self.steers = []
        self.controls = []
        self.approvals = []
        self.user_inputs = []

    async def submit(self, request, binding, event):
        self.submissions.append((request, binding, event))
        return f"task-{len(self.submissions)}", "session-1"

    async def steer(self, task_id, text, *, images=()):
        self.steers.append((task_id, text))

    async def control(self, task_id, action):
        self.controls.append((task_id, action))
        return True

    async def resolve_approval(self, task_id, request_id, decision):
        self.approvals.append((task_id, request_id, decision))
        return True

    async def resolve_user_input(
        self,
        task_id,
        request_id,
        content,
        *,
        action="submit",
    ):
        self.user_inputs.append((task_id, request_id, content, action))
        return True


class Delivery:
    def __init__(self) -> None:
        self.outputs = []

    async def deliver(self, binding, output):
        self.outputs.append((binding, output))
        return ChannelDeliveryReceipt(
            delivered=True,
            external_message_id=f"message-{len(self.outputs)}",
        )


def identity_event(
    *,
    event_id: str,
    text: str = "hello",
    kind: ChannelInputKind = ChannelInputKind.MESSAGE,
    thread_id: str = "thread-1",
) -> ChannelInputEvent:
    return ChannelInputEvent(
        thread=ChannelThreadRef("im", thread_id),
        sender=ChannelIdentity(
            "im",
            "external-alice",
            tenant_id="tenant-a",
        ),
        kind=kind,
        text=text,
        event_id=event_id,
    )


def make_service(
    tmp_path: Path,
    tasks: FakeTaskPort,
    audit=None,
) -> tuple[ChannelService, LocalChannelBindingStore]:
    bindings = LocalChannelBindingStore(tmp_path / "channel-bindings.json")
    resolver = StaticChannelIdentityResolver({
        ("im", "external-alice"): ChannelIdentityRule(
            platform_principal_id="alice",
            tenant_id="tenant-a",
        ),
    })
    return ChannelService(
        identity_resolver=resolver,
        bindings=bindings,
        tasks=tasks,
        normalizer=ChannelInputNormalizer(),
        renderer=ChannelEventRenderer(),
        policy=ChannelPolicy(),
        audit=audit,
    ), bindings


def test_channel_binds_thread_to_session_and_task(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    audit = MemoryChannelAudit()
    service, bindings = make_service(tmp_path, tasks, audit)
    event = identity_event(event_id="event-1")

    normalized = asyncio.run(service.handle_input(event))

    assert normalized.application.metadata["channel_id"] == "im"
    assert normalized.application.metadata["channel_thread_id"] == "thread-1"
    binding = bindings.get(event.thread)
    assert binding is not None
    assert binding.principal.principal_id == "alice"
    assert binding.active_task_id == "task-1"
    assert binding.session_id == "session-1"
    assert len(tasks.submissions) == 1
    assert {
        item[0] for item in audit.records
    } >= {"channel.binding", "channel.input"}

    restored = LocalChannelBindingStore(tmp_path / "channel-bindings.json")
    loaded = restored.get(event.thread)
    assert loaded is not None
    assert loaded.active_task_id == "task-1"

    with pytest.raises(ValueError, match="重复"):
        asyncio.run(service.handle_input(event))


def test_channel_routes_steering_approval_and_control(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    service, bindings = make_service(tmp_path, tasks)
    source = identity_event(event_id="event-1")
    asyncio.run(service.handle_input(source))

    asyncio.run(service.handle_input(identity_event(
        event_id="event-2",
        text="narrow scope",
    )))
    assert tasks.steers == [("task-1", "narrow scope")]

    asyncio.run(service.handle_input(ChannelInputEvent(
        thread=source.thread,
        sender=source.sender,
        kind=ChannelInputKind.APPROVAL,
        request_id="approval-1",
        decision="allow",
        event_id="event-3",
    )))
    assert tasks.approvals == [("task-1", "approval-1", "allow")]

    asyncio.run(service.handle_input(ChannelInputEvent(
        thread=source.thread,
        sender=source.sender,
        kind=ChannelInputKind.CONTROL,
        control=ChannelControlAction.PAUSE,
        event_id="event-4",
    )))
    assert tasks.controls == [
        ("task-1", ChannelControlAction.PAUSE)]
    assert bindings.get(source.thread).active_task_id == "task-1"


def test_channel_policy_rejects_rate_and_oversized_inputs() -> None:
    binding = ChannelBinding(
        thread=ChannelThreadRef("im", "thread-1"),
        principal=RuntimeIdentity("alice", "tenant-a"),
        capabilities=ChannelCapabilities(),
    )
    normalizer = ChannelInputNormalizer(ChannelPolicy(
        max_input_chars=5,
        rate_limit_events=1,
    ))
    with pytest.raises(ChannelInputRejected, match="超过渠道上限"):
        normalizer.normalize(binding, identity_event(
            event_id="long",
            text="too long",
        ))

    limited = ChannelInputNormalizer(ChannelPolicy(rate_limit_events=1))
    limited.normalize(binding, identity_event(event_id="one", text="ok"))
    with pytest.raises(ChannelInputRejected, match="速率"):
        limited.normalize(binding, identity_event(
            event_id="two", text="again"))


def test_channel_resumes_task_in_another_entrypoint(tmp_path: Path) -> None:
    tasks = FakeTaskPort()
    service, bindings = make_service(tmp_path, tasks)
    source = identity_event(event_id="event-1")
    asyncio.run(service.handle_input(source))
    target = ChannelThreadRef("web", "web-thread-1")

    rebound = service.resume_in_other_channel(
        source.thread,
        target,
        capabilities=ChannelCapabilities(supports_cards=True),
    )

    assert rebound.active_task_id == "task-1"
    assert rebound.session_id == "session-1"
    assert rebound.principal.principal_id == "alice"
    assert bindings.get(target) == rebound


def test_channel_renders_card_and_suppresses_debug_events() -> None:
    binding = ChannelBinding(
        thread=ChannelThreadRef("im", "thread-1"),
        principal=RuntimeIdentity("alice", "tenant-a"),
        capabilities=ChannelCapabilities(
            supports_cards=True,
            supports_buttons=True,
            max_text_chars=120,
        ),
    )
    renderer = ChannelEventRenderer(
        redactor=SecretRedactor(["secret-value"]))
    call = ToolCall("call-1", "run_command", {
        "command": "echo secret-value",
    })
    approval = SessionEvent(
        turn_id="turn-1",
        sequence=1,
        task_id="task-1",
        event=ApprovalRequested(
            call,
            "run secret-value command",
            request_id="approval-1",
            approval_request={
                "risk": "high",
                "command": "echo secret-value",
            },
        ),
    )

    output = renderer.render(binding, approval)

    assert output is not None
    assert output.kind is ChannelOutputKind.CARD
    assert "secret-value" not in output.text
    assert output.payload["options"] == ["allow", "deny"]
    assert renderer.render(binding, SessionEvent(
        turn_id="turn-1",
        sequence=2,
        event=LLMThinkingDelta("secret-value reasoning"),
    )) is None

    artifact = renderer.render(binding, SessionEvent(
        turn_id="turn-1",
        sequence=3,
        task_id="task-1",
        event=ArtifactLifecycleChanged(
            "artifact-1",
            "ready",
            uri="artifact://artifact-1",
        ),
    ))
    assert artifact is not None
    assert artifact.category.value == "artifact"


def test_channel_delivery_updates_cursor_only_after_success(
    tmp_path: Path,
) -> None:
    tasks = FakeTaskPort()
    service, bindings = make_service(tmp_path, tasks)
    source = identity_event(event_id="event-1")
    asyncio.run(service.handle_input(source))
    binding = bindings.get(source.thread)
    assert binding is not None
    delivery = Delivery()
    event = SessionEvent(
        turn_id="turn-1",
        sequence=7,
        task_id="task-1",
        event=ArtifactLifecycleChanged(
            "artifact-1",
            "ready",
            uri="artifact://artifact-1",
        ),
    )

    receipt = asyncio.run(service.deliver_event(
        binding, event, delivery))

    assert receipt is not None and receipt.delivered
    assert delivery.outputs[0][1].category.value == "artifact"
    updated = bindings.get(source.thread)
    assert updated is not None
    assert updated.event_cursor == "task-1:7"


def test_entrypoint_adapters_create_channel_events() -> None:
    repl = repl_input_event(
        InputAction(
            kind=InputKind.COMMAND,
            text="/status",
            command="/status",
            arguments="",
        ),
        thread_id="repl-thread",
        external_user_id="alice",
    )
    assert repl.thread.channel_id == "cli"
    assert repl.kind is ChannelInputKind.COMMAND

    approval = stream_json_input_event(
        StreamControlMessage(
            subtype="permission_response",
            request_id="approval-1",
            decision="allow",
        ),
        thread_id="stream-thread",
        external_user_id="alice",
    )
    assert approval is not None
    assert approval.kind is ChannelInputKind.APPROVAL
    assert approval.decision == "allow"


def test_agent_runtime_channel_task_port_submits_durable_query(
    tmp_path: Path,
) -> None:
    loop = AgentLoop(
        llm=MockProvider(scripted=["channel reply"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    runtime = AgentRuntime(loop)
    port = AgentRuntimeChannelTaskPort(runtime)
    binding = ChannelBinding(
        thread=ChannelThreadRef("web", "thread-1"),
        principal=RuntimeIdentity("alice", "tenant-a"),
        session_id="session-1",
    )
    event = ChannelInputEvent(
        thread=binding.thread,
        sender=ChannelIdentity(
            "web", "external-alice", tenant_id="tenant-a"),
        kind=ChannelInputKind.MESSAGE,
        text="hello",
    )
    request = ApplicationRequestFactory.from_input_source(
        "webui", goal="hello")

    async def scenario() -> None:
        task_id, session_id = await port.submit(request, binding, event)
        query = port.query(task_id)
        assert query is not None
        assert session_id == "session-1"
        assert await query.wait() == "channel reply"

    asyncio.run(scenario())
