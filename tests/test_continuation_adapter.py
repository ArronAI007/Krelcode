"""Session continuation adapter maps runtime refs to live context state."""

from __future__ import annotations

from pathlib import Path

from krelcode.decision.agent.context.context_checkpoint import ContextCheckpointStore
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.core.messages import Message
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.continuation import SessionContinuationAdapter
from krelcode.state.session.state_checkpoint import LocalStateCheckpointStore
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def test_continuation_adapter_restores_checkpoint_ref(tmp_path: Path) -> None:
    loop = AgentLoop(
        llm=MockProvider(scripted=["unused"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(
            workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    store = ContextCheckpointStore(tmp_path)
    checkpoint = store.record(
        history=[
            Message.system("SYS"),
            Message.user("original"),
            Message.assistant("answer"),
        ],
        session_id="session-1",
        turn_id="turn-1",
    )
    assert checkpoint is not None

    adapter = SessionContinuationAdapter(
        loop,
        context_checkpoints=store,
    )
    result = adapter.resume(RuntimeCheckpointRef(
        checkpoint_id=checkpoint.id,
        kind="context",
        session_id="session-1",
        turn_id="turn-1",
    ))

    assert result.checkpoint_id == checkpoint.id
    assert result.state_bundle_id.startswith("state-")
    assert result.history_messages == 3
    assert [message.content for message in loop.history] == [
        "SYS", "original", "answer"]
    assert loop.last_context_restore is not None
    state_store = LocalStateCheckpointStore(tmp_path)
    bundle = state_store.load(result.state_bundle_id)
    assert bundle is not None
    assert bundle.context_checkpoint_id == checkpoint.id
    assert bundle.history_digest


def test_continuation_captures_turn_plan_and_restores_without_directives(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from krelcode.contracts.plan import PlanControlMode, PlanNode, PlanNodeStatus
    from krelcode.contracts.plan_control import PlanControl
    from krelcode.contracts.task_lifecycle import TaskContinuation

    loop = AgentLoop(
        llm=MockProvider(scripted=["unused"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(
            workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    control = PlanControl.from_nodes(
        (
            PlanNode(
                id="inspect", objective="Inspect",
                status=PlanNodeStatus.COMPLETED,
                evidence_refs=("read:1",)),
            PlanNode(
                id="implement", objective="Implement",
                status=PlanNodeStatus.IN_PROGRESS,
                depends_on=("inspect",)),
        ),
        mode=PlanControlMode.TODO,
        trigger_fact="plan created",
    )
    loop._turn_tool_context = replace(
        loop.tool_context, plan_control=control,
        plan_control_mode=control.mode)
    adapter = SessionContinuationAdapter(
        loop,
        context_checkpoints=ContextCheckpointStore(tmp_path),
    )
    continuation = adapter._continuation(
        RuntimeCheckpointRef(
            checkpoint_id="cp-1", kind="runtime", turn_id="turn-1"),
        None,
        None,
    )
    assert continuation.plan["nodes"][1]["id"] == "implement"
    assert continuation.plan["mode"] == "todo"

    # 无 projected directive ids 时，也应从 continuation.plan 还原节点进度
    adapter._restore_applied_directives(TaskContinuation(
        objective="restore", plan=control.as_dict()))
    restored = loop.tool_context.plan_control
    assert restored is not None
    assert [node.id for node in restored.nodes] == ["inspect", "implement"]
    assert restored.nodes[1].status is PlanNodeStatus.IN_PROGRESS
