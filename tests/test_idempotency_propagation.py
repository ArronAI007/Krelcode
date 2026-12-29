"""Business operation key propagation across turn, LLM gateway and tools."""

from __future__ import annotations

from types import SimpleNamespace

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.side_effects import SideEffectIdentity
from krelcode.contracts.tool import ToolDescriptor
from krelcode.contracts.tool_execution import ActionRequest
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.decision.agent.turn.tool.action_plane import _idempotency_key
from krelcode.decision.llm.base import (
    ProviderCapabilities,
    prepare_http_request,
)
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.llm_support import idempotency_key_for_context


class _NoopTurn:
    def __init__(self) -> None:
        self.bound: dict[str, object] = {}

    def bind_session(self, session_id):
        self.bound["session"] = session_id

    def bind_call_context(self, call_id, **kwargs):
        self.bound["call_id"] = call_id
        self.bound.update(kwargs)

    def bind_runtime_identity(self, identity):
        self.bound["identity"] = identity

    def bind_environment(self, environment):
        self.bound["environment"] = environment

    def validate_harness_release(self, release):
        pass

    def validate_sandbox_binding(self, sandbox, environment):
        pass


class _PreparedProvider:
    name = "fake"
    model = "fake-model"
    capabilities = ProviderCapabilities()

    def __init__(self) -> None:
        self.seen_headers: list[dict[str, str]] = []

    def prepare_request(self, messages, tools=None):
        request = {
            "url": "https://example.invalid/chat/completions",
            "headers": {"Content-Type": "application/json"},
            "body": b'{"messages":[]}',
        }
        return prepare_http_request(
            provider=self.name,
            model=self.model,
            request=request,
        )

    async def stream_prepared(self, prepared):
        self.seen_headers.append(dict(prepared.headers))
        return
        yield  # pragma: no cover


def _task() -> RuntimeTask:
    application = ApplicationRequestFactory.from_input_source(
        "sdk", goal="idempotent task")
    return RuntimeTask(
        turn_id="turn-1",
        message="idempotent task",
        application=application,
        task_id="task-1",
        business_task_id="business-1",
        runtime_execution_id="exec-1",
        call_id="call-1",
        idempotency_key="biz-op-1",
    )


def test_runtime_task_idempotency_key_reaches_turn_context() -> None:
    turn = _NoopTurn()
    executor = LoopTurnExecutor(turn, session_id="session-1")
    task = _task()
    executor.bind_recovery_context(task)
    assert turn.bound["idempotency_key"] == "biz-op-1"
    assert turn.bound["task_id"] == task.task_id
    assert turn.bound["business_task_id"] == "business-1"


def test_gateway_context_idempotency_key_is_composed_and_injected() -> None:
    context = GatewayContext(
        request_id="turn-1:model:1",
        idempotency_key="biz-op-1",
    )
    assert context.as_dict()["idempotency_key"] == "biz-op-1"
    assert idempotency_key_for_context(context) == (
        "biz-op-1:turn-1:model:1")
    provider = _PreparedProvider()
    gateway = LLMGateway({"fake": provider}, default_provider="fake")
    prepared = gateway.prepare_request(
        [Message.user("hello")], None, context=context)
    assert prepared.headers["Idempotency-Key"] == (
        "biz-op-1:turn-1:model:1")
    no_key = gateway.prepare_request(
        [Message.user("hello")], None,
        context=GatewayContext(request_id="turn-1:model:2"))
    assert "Idempotency-Key" not in no_key.headers


def test_tool_action_and_side_effect_identity_include_business_operation() -> None:
    call = ToolCall("call-1", "write_file", {"path": "a.txt", "content": "x"})
    first = _idempotency_key(call, "biz-op-1")
    second = _idempotency_key(call, "biz-op-2")
    assert first.startswith("action-")
    assert first != second
    assert _idempotency_key(call, "biz-op-1") == first

    effect1 = SideEffectIdentity.derive(
        task_id="task-1",
        turn_id="turn-1",
        tool_name="write_file",
        tool_call_id="call-1",
        arguments=call.arguments,
        business_operation_id="biz-op-1",
    )
    effect2 = SideEffectIdentity.derive(
        task_id="task-1",
        turn_id="turn-1",
        tool_name="write_file",
        tool_call_id="call-1",
        arguments=call.arguments,
        business_operation_id="biz-op-2",
    )
    assert effect1.effect_id != effect2.effect_id
    assert effect1.idempotency_key != effect2.idempotency_key
