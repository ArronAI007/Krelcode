"""Optional durable-tool lifecycle and external operation waits."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.external_state import ExternalObjectRef
from krelcode.contracts.loop import WaitCondition
from krelcode.contracts.tool import (
    DurableTool,
    DurableToolOperation,
    DurableToolStatus,
    SideEffectKind,
    ToolContext,
    ToolDescriptor,
    ToolResult,
    ToolSideEffectContract,
)
from krelcode.contracts.tool_execution import ToolIntent
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.core.messages import ToolCall
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.tools.runtime.execution import LocalToolRuntime
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.task_recovery import SessionTaskRecoveryVerifier


class LongRunningTool:
    name = "long_ci"
    description = "Run a long external CI operation."
    parameters = {
        "type": "object",
        "properties": {"operation_id": {"type": "string"}},
        "required": ["operation_id"],
    }
    side_effect_contract = ToolSideEffectContract(
        kind=SideEffectKind.EXTERNAL_STATE,
        replay_safe=False,
        idempotent=True,
        idempotency_capability="request_key",
        authoritative_system="ci",
        authoritative_object_type="build",
        authoritative_query={"operation": "get_build"},
        operation_id_argument="operation_id",
        compensation_tool="request_human_compensation",
        compensation_idempotent=True,
    )

    def __init__(self) -> None:
        self.inspections = 0
        self.cancelled: list[str] = []

    async def start(
        self,
        args: dict[str, object],
        ctx: ToolContext,
    ) -> DurableToolOperation:
        del ctx
        operation_id = str(args["operation_id"])
        return DurableToolOperation(
            operation_id=operation_id,
            tool_name=self.name,
            status=DurableToolStatus.QUEUED,
            external_ref=ExternalObjectRef(
                system="ci",
                object_id=operation_id,
                object_type="build",
                query_operation="get_build",
            ),
            poll_after=time.time(),
            deadline_at=time.time() + 1.0,
        )

    async def inspect(
        self,
        operation_id: str,
        ctx: ToolContext,
    ) -> DurableToolOperation:
        del ctx
        self.inspections += 1
        if self.inspections == 1:
            return DurableToolOperation(
                operation_id=operation_id,
                tool_name=self.name,
                status=DurableToolStatus.RUNNING,
                external_ref=ExternalObjectRef(
                    system="ci",
                    object_id=operation_id,
                    object_type="build",
                    query_operation="get_build",
                ),
                poll_after=time.time(),
                deadline_at=time.time() + 1.0,
            )
        return DurableToolOperation(
            operation_id=operation_id,
            tool_name=self.name,
            status=DurableToolStatus.SUCCEEDED,
            result=ToolResult(
                content="build passed",
                data={"result": "passed"},
            ),
            external_ref=ExternalObjectRef(
                system="ci",
                object_id=operation_id,
                object_type="build",
                query_operation="get_build",
            ),
        )

    async def resume(
        self,
        operation_id: str,
        ctx: ToolContext,
    ) -> DurableToolOperation:
        return await self.inspect(operation_id, ctx)

    async def cancel(
        self,
        operation_id: str,
        ctx: ToolContext,
    ) -> DurableToolOperation:
        del ctx
        self.cancelled.append(operation_id)
        return DurableToolOperation(
            operation_id=operation_id,
            tool_name=self.name,
            status=DurableToolStatus.CANCELLED,
            error="cancelled",
        )


class Resolver:
    def __init__(self, tool: LongRunningTool) -> None:
        self.tool = tool

    def get_tool(self, name: str) -> LongRunningTool | None:
        return self.tool if name == self.tool.name else None


def test_durable_tool_start_inspect_and_record_operation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        tool = LongRunningTool()
        recorded: list[DurableToolOperation] = []
        waits: list[WaitCondition] = []
        resumed: list[str] = []

        async def record(operation: DurableToolOperation) -> None:
            recorded.append(operation)

        async def wait(condition: WaitCondition) -> None:
            waits.append(condition)

        async def resume(request_id: str) -> None:
            resumed.append(request_id)

        context = ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
            durable_operation_recorder=record,
            waiting_emitter=wait,
            resume_emitter=resume,
        )
        descriptor = ToolDescriptor(
            side_effect=tool.side_effect_contract,
        )
        intent = ToolIntent(
            call=ToolCall(
                id="call-ci",
                name=tool.name,
                arguments={"operation_id": "build-42"},
            ),
            descriptor=descriptor,
            parameters=tool.parameters,
            context=context,
        )

        result = await LocalToolRuntime(Resolver(tool)).execute(intent)

        assert not result.is_error
        assert result.content == "build passed"
        assert result.data["durable_operation"]["operation_id"] == "build-42"
        assert result.data["result"] == "passed"
        assert tool.inspections == 2
        assert waits
        assert waits[0].kind.value == "external_operation"
        assert recorded[0].status is DurableToolStatus.QUEUED
        assert recorded[-1].status is DurableToolStatus.SUCCEEDED
        assert resumed == ["build-42"]
        assert isinstance(tool, DurableTool)

    asyncio.run(scenario())


def test_tool_catalog_fingerprint_tracks_semantics_not_only_name() -> None:
    tool = LongRunningTool()
    original = ToolRegistry()
    original.register(tool, descriptor=ToolDescriptor(
        version="1",
        side_effect=tool.side_effect_contract,
    ))
    changed_version = ToolRegistry()
    changed_version.register(tool, descriptor=ToolDescriptor(
        version="2",
        side_effect=tool.side_effect_contract,
    ))
    changed_contract = ToolRegistry()
    changed_contract.register(tool, descriptor=ToolDescriptor(
        version="1",
        side_effect=ToolSideEffectContract(
            kind=SideEffectKind.EXTERNAL_STATE,
            replay_safe=False,
            idempotent=True,
            idempotency_capability="native",
            authoritative_system="ci-v2",
            authoritative_object_type="build",
            authoritative_query={"operation": "get_build_v2"},
            operation_id_argument="operation_id",
            compensation_tool="request_human_compensation",
            compensation_idempotent=True,
        ),
    ))

    assert original.fingerprints()[tool.name] != (
        changed_version.fingerprints()[tool.name])
    assert original.fingerprints()[tool.name] != (
        changed_contract.fingerprints()[tool.name])
    assert original.catalog_digest() != changed_version.catalog_digest()


def test_recovery_rejects_same_tool_name_with_changed_semantics(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        tool = LongRunningTool()
        registry = ToolRegistry()
        registry.register(tool, descriptor=ToolDescriptor(
            version="1",
            side_effect=tool.side_effect_contract,
        ))
        loop = AgentLoop(
            llm=MockProvider(scripted=["unused"]),
            registry=registry,
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        continuation = TaskContinuation(
            objective="resume long operation",
            metadata={
                "tool_catalog_digest": registry.catalog_digest(),
                "tool_catalog_fingerprint_version": 2,
                "tool_fingerprints": registry.fingerprints(),
            },
        )
        changed = ToolRegistry()
        changed.register(tool, descriptor=ToolDescriptor(
            version="2",
            side_effect=tool.side_effect_contract,
        ))
        changed_loop = AgentLoop(
            llm=MockProvider(scripted=["unused"]),
            registry=changed,
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        task = RuntimeTask(
            task_id="task",
            turn_id="turn",
            message="resume long operation",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="resume long operation",
            ),
        )
        state = RuntimeTaskState(
            task_id="task",
            turn_id="turn",
            status="interrupted",
        )

        decision = await SessionTaskRecoveryVerifier(
            changed_loop).verify(task, state, continuation)

        assert not decision.allowed
        failed = {item.code: item for item in decision.failed_checks}
        assert "tool_catalog" in failed
        assert "tool catalog changed" in failed["tool_catalog"].reason

    asyncio.run(scenario())
