"""Persistent Task-to-Session binding and cross-process recovery scope."""

from __future__ import annotations

from pathlib import Path
import asyncio

import pytest

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_session_binding import TaskSessionBinding
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.storage.task_session_binding_store import LocalTaskSessionBindingStore
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def _binding(
    *,
    binding_id: str = "binding-1",
    session_id: str = "session-b",
) -> TaskSessionBinding:
    return TaskSessionBinding(
        binding_id=binding_id,
        task_id="task-a",
        session_id=session_id,
        tenant_id="tenant-a",
        principal_id="principal-a",
        authority_ref="task-session-grant",
        authority_verified=True,
        checkpoint_id="checkpoint-a",
        allowed_workspace_ids=("workspace-a",),
    )


def test_task_session_binding_survives_process_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "task-session-bindings.json"
    first = LocalTaskSessionBindingStore(path)
    first.bind(_binding())

    restored = LocalTaskSessionBindingStore(path)
    binding = restored.for_task("task-a")
    assert binding is not None
    assert binding.session_id == "session-b"
    assert restored.verify(
        binding_id=binding.binding_id,
        task_id="task-a",
        session_id="session-b",
        tenant_id="tenant-a",
        principal_id="principal-a",
        checkpoint_id="checkpoint-a",
        workspace_id="workspace-a",
    ).allowed

    denied = restored.verify(
        binding_id=binding.binding_id,
        task_id="task-a",
        session_id="session-c",
        tenant_id="tenant-a",
        principal_id="principal-a",
        checkpoint_id="checkpoint-a",
        workspace_id="workspace-a",
    )
    assert not denied.allowed
    assert "session scope" in " ".join(denied.reasons)


def test_task_session_binding_revoke_and_rebind_are_durable(
    tmp_path: Path,
) -> None:
    path = tmp_path / "task-session-bindings.json"
    store = LocalTaskSessionBindingStore(path)
    store.bind(_binding())
    store.revoke(
        "binding-1",
        actor_id="owner-a",
        reason="handoff to another client",
    )
    replacement = store.bind(_binding(
        binding_id="binding-2",
        session_id="session-c",
    ))
    assert replacement.session_id == "session-c"

    restored = LocalTaskSessionBindingStore(path)
    assert restored.get("binding-1").status().value == "revoked"
    assert restored.for_task("task-a").session_id == "session-c"

    with pytest.raises(ValueError, match="active Session binding"):
        store.bind(_binding(
            binding_id="binding-3",
            session_id="session-d",
        ))


def test_cross_session_recovery_requires_explicit_binding(
    tmp_path: Path,
) -> None:
    class BlockingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(30)
            return "never"

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=["recovered"]),
            registry=ToolRegistry([]),
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        task_runtime = LocalTaskRuntime(
            state_path=tmp_path / "runtime" / "tasks.json",
        )
        blocking = BlockingExecutor()
        task = RuntimeTask(
            task_id="cross-session-task",
            turn_id="turn-cross-session",
            message="continue in another client",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="continue in another client",
            ),
            origin_session_id="session-a",
        )
        handle = task_runtime.submit(task, blocking)
        await blocking.started.wait()
        await task_runtime.pause(handle.task_id)

        bindings = LocalTaskSessionBindingStore(
            tmp_path / "task-session-bindings.json")
        runtime = AgentRuntime(
            loop,
            task_runtime=task_runtime,
            task_session_bindings=bindings,
            runtime_identity=RuntimeIdentity(
                principal_id="local",
                tenant_id="local",
            ),
        )
        runtime.bind_session("session-b")
        with pytest.raises(
            RuntimeError,
            match="跨 Session 继续需要显式 TaskSessionBinding",
        ):
            await runtime.recover_task(handle.task_id)

        bindings.bind(TaskSessionBinding(
            binding_id="cross-session-binding",
            task_id=handle.task_id,
            session_id="session-b",
            tenant_id="local",
            principal_id="local",
            authority_ref="local-session-handoff",
            authority_verified=True,
        ))
        query = await runtime.recover_task(handle.task_id)
        assert await query.wait() == "recovered"

    asyncio.run(scenario())
