"""Agent gateway task routing and lifecycle."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from krelcode.contracts.gateway_decision import GatewayDependencyMode, GatewayLayer, GatewayQuota
from krelcode.contracts.gateway_request import AgentGatewayRequest, GatewayContext
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.release_rollback import RollbackTaskMode
from krelcode.contracts.identity import HarnessReleaseIdentity
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskHandle, RuntimeTaskRuntimePort
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.scheduling.gateway.agent import AgentGateway, AgentRoute, AgentRouteHealth
from krelcode.scheduling.gateway.audit import InMemoryGatewayAudit
from krelcode.scheduling.gateway.quota import InMemoryGatewayQuota


class FakeExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.message}"


class FakeHandle(RuntimeTaskHandle):
    def __init__(self, task_id: str, turn_id: str) -> None:
        self._task_id = task_id
        self._turn_id = turn_id

    @property
    def task_id(self) -> str:
        return self._task_id

    @property
    def turn_id(self) -> str:
        return self._turn_id

    @property
    def state(self) -> RuntimeTaskState:
        return RuntimeTaskState(
            self._task_id,
            self._turn_id,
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
        self.task = task
        self.executor = executor
        return FakeHandle("task-1", task.turn_id)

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


def test_agent_gateway_submits_task_and_releases_slot() -> None:
    runtime = FakeRuntime()
    quota = InMemoryGatewayQuota(GatewayQuota(
        max_concurrent=1,
        max_requests_per_minute=10,
        max_tokens_per_minute=10,
    ))
    audit = InMemoryGatewayAudit()
    gateway = AgentGateway(
        runtime,
        default_executor=FakeExecutor(),
        allowed_agents=("default",),
        quota=quota,
        audit=audit,
    )

    async def run() -> None:
        result = await gateway.submit(AgentGatewayRequest(
            context=GatewayContext(
                request_id="req-1",
                turn_id="turn-1",
                workspace_id="workspace-1",
                agent_id="default",
                project_id="project-stable",
                metadata={"workload_id": "workload-ci"},
            ),
            message="implement",
            session_id="session-1",
            application=ApplicationRequestFactory.from_input_source(
                "sdk", goal="implement"),
        ))
        assert result.accepted
        assert result.task_id == "task-1"
        assert runtime.task is not None
        assert runtime.task.metadata["gateway_request_id"] == "req-1"
        assert runtime.task.attribution.project_id == "project-stable"
        assert runtime.task.attribution.workload_id == "workload-ci"
        assert quota.snapshot(
            layer=GatewayLayer.AGENT)["active"] == 1
        concurrency = gateway.concurrency_snapshot()
        assert concurrency.gateway_inflight_requests == 1
        assert concurrency.runtime_queued_tasks == 0
        assert concurrency.runtime_active_leases == 0
        assert runtime.executor is not None
        assert await runtime.executor.execute(runtime.task) == "done:implement"
        assert quota.snapshot(
            layer=GatewayLayer.AGENT)["active"] == 0
        assert gateway.concurrency_snapshot().gateway_inflight_requests == 0
        settled = next(
            item for item in audit.records
            if item.action == "agent.execution_settled")
        assert settled.evaluation_trace["final_decision"] == "succeeded"
        assert [
            step["stage"]
            for step in settled.evaluation_trace["steps"]
        ] == ["authentication", "authority", "budget", "execution"]
        assert settled.evaluation_trace["steps"][2]["reservation_id"]
        assert any(
            step["stage"] == "execution"
            for step in settled.evaluation_trace["steps"]
        )
        submitted = next(
            item for item in audit.records if item.action == "agent.submit")
        assert submitted.correlation.request_id == "req-1"
        assert submitted.correlation.task_id == "task-1"
        assert submitted.correlation.turn_id == "turn-1"
        assert submitted.correlation.workspace_id == "workspace-1"

    asyncio.run(run())


def test_agent_gateway_rejects_disallowed_definition() -> None:
    gateway = AgentGateway(
        FakeRuntime(),
        default_executor=FakeExecutor(),
        allowed_agents=("review",),
    )

    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="req-1"),
        message="implement",
        agent_definition="implementer",
    )))

    assert not result.accepted
    assert "允许列表" in result.reason


def test_agent_gateway_strict_mode_requires_policy_and_dependencies() -> None:
    audit = InMemoryGatewayAudit()
    gateway = AgentGateway(
        FakeRuntime(),
        default_executor=FakeExecutor(),
        quota=InMemoryGatewayQuota(),
        audit=audit,
        dependency_mode=GatewayDependencyMode.STRICT,
    )

    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="req-strict"),
        message="implement",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="implement"),
    )))
    assert result.accepted is False
    assert "agent policy" in result.reason
    assert audit.records[-1].action == "agent.dependency_deny"


def test_agent_gateway_filters_capabilities_environment_and_version() -> None:
    gateway = AgentGateway(
        FakeRuntime(),
        routes={
            "lower-priority": AgentRoute(
                name="lower-priority",
                executor=FakeExecutor(),
                agent_definition="coder",
                capability_tags=("coding", "workspace_write"),
                environment_requirements=("linux", "container"),
                version="1.2.0",
                priority=1,
            ),
            "preferred": AgentRoute(
                name="preferred",
                executor=FakeExecutor(),
                agent_definition="coder",
                capability_tags=("coding", "workspace_write"),
                environment_requirements=("linux", "container"),
                version="1.8.0",
                priority=10,
            ),
            "wrong-capability": AgentRoute(
                name="wrong-capability",
                executor=FakeExecutor(),
                agent_definition="coder",
                capability_tags=("review",),
                environment_requirements=("linux",),
                version="2.0.0",
            ),
        },
    )
    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="route-capabilities"),
        message="implement",
        agent_definition="coder",
        required_capabilities=("coding", "workspace_write"),
        environment_requirements=("linux", "container"),
        required_version_range=">=1.0,<2.0",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="implement"),
    )))

    assert result.accepted
    assert result.route == "preferred"
    candidates = {
        item["name"]: item for item in result.metadata["routing"]["candidates"]
    }
    assert candidates["wrong-capability"]["eligible"] is False
    assert any(
        "缺少能力标签" in reason
        for reason in candidates["wrong-capability"]["reasons"]
    )
    assert any(
        "版本不兼容" in reason
        for reason in candidates["wrong-capability"]["reasons"]
    )


def test_agent_gateway_checks_workspace_affinity_before_selection() -> None:
    class AffinityStore:
        def get(self, session_id):
            assert session_id == "session-affinity"
            return type("Affinity", (), {"workspace_id": "workspace-a"})()

    gateway = AgentGateway(
        FakeRuntime(),
        affinity_store=AffinityStore(),
        routes={
            "workspace-a": AgentRoute(
                name="workspace-a",
                executor=FakeExecutor(),
                workspace_ids=("workspace-a",),
                health=AgentRouteHealth.DEGRADED,
            ),
            "workspace-b": AgentRoute(
                name="workspace-b",
                executor=FakeExecutor(),
                workspace_ids=("workspace-b",),
            ),
        },
    )
    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="route-affinity"),
        message="continue",
        session_id="session-affinity",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="continue"),
    )))

    assert result.accepted
    assert result.route == "workspace-a"
    assert result.metadata["routing"]["workspace_id"] == "workspace-a"

    conflict = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="route-affinity-conflict"),
        message="continue",
        session_id="session-affinity",
        workspace_id="workspace-conflict",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="continue"),
    )))
    assert conflict.accepted is False
    assert "Workspace affinity 冲突" in conflict.reason


def test_agent_gateway_uses_only_explicit_route_fallbacks() -> None:
    gateway = AgentGateway(
        FakeRuntime(),
        routes={
            "primary": AgentRoute(
                name="primary",
                executor=FakeExecutor(),
                health=AgentRouteHealth.UNAVAILABLE,
                fallback_routes=("backup",),
            ),
            "backup": AgentRoute(
                name="backup",
                executor=FakeExecutor(),
                agent_definition="backup",
            ),
            "implicit": AgentRoute(
                name="implicit",
                executor=FakeExecutor(),
            ),
        },
    )
    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="route-fallback"),
        message="continue",
        route_key="primary",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="continue"),
    )))

    assert result.accepted
    assert result.route == "backup"
    assert result.metadata["routing"]["fallback_used"] is True
    assert {
        item["name"] for item in result.metadata["routing"]["candidates"]
    } == {"primary", "backup"}


def test_agent_gateway_reports_explicit_unroutable_reason() -> None:
    gateway = AgentGateway(
        FakeRuntime(),
        routes={
            "primary": AgentRoute(
                name="primary",
                executor=FakeExecutor(),
                health=AgentRouteHealth.UNAVAILABLE,
            ),
            "not-declared-as-fallback": AgentRoute(
                name="not-declared-as-fallback",
                executor=FakeExecutor(),
            ),
        },
    )
    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="route-unavailable"),
        message="continue",
        route_key="primary",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="continue"),
    )))

    assert result.accepted is False
    assert "健康状态不可路由" in result.reason
    assert result.metadata["routing"]["fallback_used"] is False


def test_agent_gateway_routes_to_selected_canary_release() -> None:
    runtime = FakeRuntime()

    class ReleaseControl:
        def __init__(self) -> None:
            self.routing_keys: list[str] = []

        def route(self, batch_id: str, **_kwargs: object) -> object:
            assert batch_id == "batch-candidate"
            self.routing_keys.append(str(_kwargs.get("routing_key") or ""))
            return SimpleNamespace(to_dict=lambda: {
                "selected_batch_id": "batch-candidate",
                "selected_release_id": "runtime-candidate",
                "selected_release_hash": "hash-candidate",
                "current_batch_id": "batch-current",
                "current_release_id": "runtime-current",
                "canary": True,
                "bucket": 0.1,
                "reason": "canary bucket selected",
            })

    candidate = AgentRoute(
        "candidate",
        executor=FakeExecutor(),
        agent_definition="candidate",
        release_batch_id="batch-candidate",
        runtime_release_id="runtime-candidate",
        runtime_release_hash="hash-candidate",
        release_stage="canary",
        harness_release=HarnessReleaseIdentity(
            release_id="runtime-candidate",
            release_hash="hash-candidate",
            prompt_release_id="prompt-candidate",
            prompt_release_hash="prompt-hash-candidate",
            release_batch_id="batch-candidate",
            release_stage="canary",
        ),
    )
    current = AgentRoute(
        "current",
        executor=FakeExecutor(),
        agent_definition="current",
        fallback_routes=("candidate",),
        release_batch_id="batch-current",
        runtime_release_id="runtime-current",
        runtime_release_hash="hash-current",
        release_stage="active",
        harness_release=HarnessReleaseIdentity(
            release_id="runtime-current",
            release_hash="hash-current",
            prompt_release_id="prompt-current",
            prompt_release_hash="prompt-hash-current",
            release_batch_id="batch-current",
            release_stage="active",
        ),
    )
    release_control = ReleaseControl()
    gateway = AgentGateway(
        runtime,
        routes={"current": current, "candidate": candidate},
        allowed_agents=("current", "candidate"),
        harness_release=HarnessReleaseIdentity(
            release_id="runtime-current",
            release_hash="hash-current",
            release_batch_id="batch-current",
            release_stage="active",
        ),
        release_control=release_control,
    )

    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(
            request_id="canary-request",
            session_id="session-canary",
            task_id="task-stable",
            metadata={"release_canary_batch_id": "batch-candidate"},
        ),
        message="implement",
        route_key="current",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="implement"),
    )))

    assert result.accepted
    assert result.route == "candidate"
    assert runtime.task is not None
    assert runtime.task.harness_release.release_batch_id == (
        "batch-candidate")
    assert runtime.task.harness_release.release_hash == "hash-candidate"

    second = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(
            request_id="canary-request-2",
            session_id="different-session",
            task_id="task-stable",
            metadata={"release_canary_batch_id": "batch-candidate"},
        ),
        message="continue",
        route_key="current",
        metadata={"release_routing_key": "untrusted-caller-choice"},
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="continue"),
    )))
    assert second.accepted
    assert len(release_control.routing_keys) == 2
    assert release_control.routing_keys[0] == release_control.routing_keys[1]
    assert second.metadata["routing"]["release_routing"][
        "routing_key_source"] == "authenticated_task_id"


def test_agent_gateway_release_rollback_reports_task_residuals() -> None:
    class RollbackRuntime(FakeRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.status = RuntimeTaskStatus.RUNNING

        def inspect(self, task_id: str) -> RuntimeTaskState:
            return RuntimeTaskState(
                task_id,
                "turn-1",
                self.status,
                side_effects=(
                    TaskSideEffectRecord(
                        "effect-1",
                        task_id,
                        "file",
                        "README.md",
                        status=SideEffectStatus.COMMITTED,
                    ),
                    TaskSideEffectRecord(
                        "effect-2",
                        task_id,
                        "mcp",
                        "remote-object",
                        status=SideEffectStatus.UNKNOWN,
                    ),
                ),
            )

        async def cancel(self, task_id: str) -> bool:
            self.status = RuntimeTaskStatus.CANCELLED
            return True

    runtime = RollbackRuntime()
    gateway = AgentGateway(
        runtime,
        default_executor=FakeExecutor(),
        harness_release=HarnessReleaseIdentity(
            release_id="runtime-rollback",
            release_hash="hash-rollback",
            release_batch_id="batch-rollback",
            release_stage="canary",
        ),
    )
    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="rollback-task"),
        message="implement",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="implement"),
    )))
    assert result.accepted

    snapshot = asyncio.run(gateway.prepare_release_rollback(
        "batch-rollback",
        mode=RollbackTaskMode.CANCEL,
    ))

    assert snapshot.cancelled_task_ids == ("task-1",)
    assert snapshot.side_effects.committed == 1
    assert snapshot.side_effects.unknown == 1
    assert snapshot.budget.status == "unknown"


def test_agent_gateway_local_mode_uses_direct_executor_fast_path() -> None:
    executor = FakeExecutor()
    runtime = FakeRuntime()
    gateway = AgentGateway(
        runtime,
        default_executor=executor,
        allowed_agents=("default",),
        mode="local",
    )
    request = AgentGatewayRequest(
        context=GatewayContext(
            request_id="req-local",
            turn_id="turn-local",
            workspace_id="workspace-local",
            agent_id="default",
        ),
        message="hello",
        session_id="session-local",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="hello"),
    )
    result = asyncio.run(gateway.submit(request))
    assert result.accepted
    assert runtime.executor is executor

    service_runtime = FakeRuntime()
    service_gateway = AgentGateway(
        service_runtime,
        default_executor=executor,
        allowed_agents=("default",),
        mode="service",
    )
    service_result = asyncio.run(service_gateway.submit(request))
    assert service_result.accepted
    assert service_runtime.executor is not executor
