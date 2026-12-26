"""AgentGateway remote route executes through the remote task contract."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.gateway_request import AgentGatewayRequest, GatewayContext
from krelcode.contracts.remote_task import RemoteTaskEventPage, RemoteTaskResult, RemoteTaskSnapshot
from krelcode.contracts.remote_task_derivation import project_remote_runtime_status
from krelcode.contracts.remote_agent import RemoteAgentDescriptor, RemoteTaskBinding, RemoteTaskRequest
from krelcode.contracts.remote_wire import RemoteTaskControl, RemoteTaskStatus
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskHandle, RuntimeTaskRuntimePort
from krelcode.scheduling.gateway.agent import AgentGateway
from krelcode.scheduling.gateway.remote_agent import RemoteAgentTaskExecutor


class FakeTransport:
    def __init__(self) -> None:
        self.request: RemoteTaskRequest | None = None
        self.binding: RemoteTaskBinding | None = None

    async def describe(self, agent_id: str) -> RemoteAgentDescriptor:
        return RemoteAgentDescriptor(
            agent_id=agent_id,
            name="remote-reviewer",
            protocol="test-a2a",
        )

    async def submit(self, request: RemoteTaskRequest) -> RemoteTaskBinding:
        self.request = request
        self.binding = RemoteTaskBinding(
            local_task_id=request.local_task_id,
            remote_task_id="remote-task-1",
            agent_id=request.agent_id,
            protocol="test-a2a",
            tenant_id=request.tenant_id,
            principal_id=request.principal_id,
        )
        return self.binding

    async def events(
        self,
        binding: RemoteTaskBinding,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> RemoteTaskEventPage:
        return RemoteTaskEventPage(binding=binding)

    async def inspect(self, binding: RemoteTaskBinding) -> RemoteTaskSnapshot:
        return RemoteTaskSnapshot(
            binding=binding,
            status=RemoteTaskStatus.COMPLETED,
            progress=1.0,
            result=RemoteTaskResult(
                status=RemoteTaskStatus.COMPLETED,
                summary="remote review complete",
                structured_output={"accepted": True},
            ),
        )

    async def control(
        self,
        binding: RemoteTaskBinding,
        action: RemoteTaskControl | str,
    ) -> RemoteTaskSnapshot:
        return RemoteTaskSnapshot(
            binding=binding,
            status=RemoteTaskStatus.CANCELLED,
        )

    async def wait(
        self,
        binding: RemoteTaskBinding,
        *,
        timeout: float | None = None,
    ) -> RemoteTaskSnapshot:
        return await self.inspect(binding)


class FakeHandle(RuntimeTaskHandle):
    def __init__(self, task: RuntimeTask) -> None:
        self._task = task

    @property
    def task_id(self) -> str:
        return self._task.task_id

    @property
    def turn_id(self) -> str:
        return self._task.turn_id

    @property
    def state(self) -> RuntimeTaskState:
        return RuntimeTaskState(
            self.task_id,
            self.turn_id,
            RuntimeTaskStatus.RUNNING,
        )

    @property
    def done(self) -> bool:
        return False

    async def wait(self) -> str:
        return ""

    async def cancel(self) -> None:
        return None

    async def pause(self) -> bool:
        return True

    async def resume(self) -> bool:
        return True


class FakeRuntime(RuntimeTaskRuntimePort):
    def __init__(self) -> None:
        self.task: RuntimeTask | None = None
        self.executor: RuntimeTaskExecutorPort | None = None

    def submit(
        self,
        task: RuntimeTask,
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle:
        self.task = replace(task, task_id="local-task-1")
        self.executor = executor
        return FakeHandle(self.task)

    async def cancel(self, task_id: str) -> bool:
        return True

    async def pause(self, task_id: str) -> bool:
        return True

    async def resume(self, task_id: str) -> bool:
        return True

    def inspect(self, task_id: str) -> RuntimeTaskState:
        raise KeyError(task_id)

    def state_ref(self, task_id: str):
        raise KeyError(task_id)

    def checkpoint(self, task_id: str):
        return None

    def record_checkpoint(self, task_id: str, checkpoint: object):
        raise KeyError(task_id)


def test_agent_gateway_remote_route_uses_task_contract() -> None:
    async def scenario() -> None:
        runtime = FakeRuntime()
        transport = FakeTransport()
        executor = RemoteAgentTaskExecutor(
            transport,
            "reviewer",
            poll_interval=0.01,
        )
        gateway = AgentGateway(
            runtime,
            default_executor=executor,
            allowed_agents=("default",),
        )
        submitted = await gateway.submit(AgentGatewayRequest(
            context=GatewayContext(
                request_id="req-1",
                tenant_id="tenant-1",
                principal_id="user-1",
                trace_id="trace-1",
            ),
            message="review patch",
            application=ApplicationRequestFactory.from_input_source(
                "sdk", goal="review patch"),
        ))

        assert submitted.accepted
        assert runtime.task is not None
        assert runtime.executor is not None
        result = await runtime.executor.execute(runtime.task)

        assert result == '{"accepted": true}'
        assert transport.request is not None
        assert transport.request.local_task_id == "local-task-1"
        assert transport.request.tenant_id == "tenant-1"
        assert transport.request.principal_id == "user-1"
        assert executor.remote_task_id("local-task-1") == "remote-task-1"
        assert executor.snapshot("local-task-1") is not None

    asyncio.run(scenario())


def test_remote_waiting_paused_and_input_states_project_to_runtime() -> None:
    class SequenceTransport(FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.statuses = [
                RemoteTaskStatus.WAITING,
                RemoteTaskStatus.INPUT_REQUIRED,
                RemoteTaskStatus.PAUSED,
                RemoteTaskStatus.RUNNING,
                RemoteTaskStatus.COMPLETED,
            ]

        async def inspect(self, binding):
            status = self.statuses.pop(0)
            return RemoteTaskSnapshot(
                binding=binding,
                status=status,
                message=f"remote {status.value}",
                result=(
                    RemoteTaskResult(
                        status=RemoteTaskStatus.COMPLETED,
                        summary="done",
                    )
                    if status is RemoteTaskStatus.COMPLETED else None
                ),
            )

    async def scenario() -> None:
        transport = SequenceTransport()
        projections = []
        executor = RemoteAgentTaskExecutor(
            transport,
            "reviewer",
            poll_interval=0.001,
            state_observer=lambda _task, projection: projections.append(
                projection),
        )
        runtime = FakeRuntime()
        task = RuntimeTask(
            task_id="local-task-projections",
            turn_id="turn-projections",
            message="review",
            application=ApplicationRequestFactory.from_input_source(
                "sdk", goal="review"),
        )

        assert await executor.execute(task) == "done"
        assert [
            RuntimeTaskStatus(item.runtime_status)
            for item in projections
        ] == [
            RuntimeTaskStatus.WAITING,
            RuntimeTaskStatus.WAITING,
            RuntimeTaskStatus.PAUSED,
            RuntimeTaskStatus.RUNNING,
            RuntimeTaskStatus.COMPLETED,
        ]
        assert projections[0].wait_condition is not None
        assert projections[0].wait_condition.kind.value == "external_event"
        assert projections[1].wait_condition is not None
        assert projections[1].wait_condition.kind.value == "user_input"
        assert executor.runtime_projection(
            "local-task-projections").runtime_status is RuntimeTaskStatus.COMPLETED

    asyncio.run(scenario())


def test_remote_waiting_projection_is_protocol_neutral() -> None:
    binding = RemoteTaskBinding(
        local_task_id="local",
        remote_task_id="remote",
        agent_id="agent",
    )
    projection = project_remote_runtime_status(RemoteTaskSnapshot(
        binding=binding,
        status=RemoteTaskStatus.WAITING,
        message="remote dependency pending",
    ))
    assert projection.runtime_status is RuntimeTaskStatus.WAITING
    assert projection.wait_condition is not None
    assert projection.wait_condition.resume_token == "remote"
