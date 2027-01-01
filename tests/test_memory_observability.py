"""Memory operations are first-class structured observability records."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.core.context_events import MemoryWritten
from krelcode.core.trace_spans import execution_trace_context
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.state.session.controller import SessionController
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_lineage import (
    MemoryLineageRecorder,
    MemoryLineageStore,
)
from krelcode.state.session.memory_tool import MemorySearchTool
from krelcode.contracts.runtime_ports import RuntimeSnapshot


TRACE_ID = "a" * 32
SPAN_ID = "b" * 16


def _loop_and_store(tmp_path: Path) -> tuple[AgentLoop, MemoryStore, MemoryLineageRecorder, list[object]]:
    loop = AgentLoop(
        llm=MockProvider(scripted=["ok"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    loop.memory_store = store
    recorder = MemoryLineageRecorder(store.memory_dir / "lineage.jsonl")
    store.attach_memory_operation_recorder(recorder)
    events: list[object] = []
    loop.bus.subscribe(recorder.on_event)
    loop.bus.subscribe(events.append)
    return loop, store, recorder, events


def test_memory_command_operations_are_structured_ledger_records(tmp_path: Path) -> None:
    loop, store, recorder, events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)

    async def scenario() -> str:
        with execution_trace_context(
            trace_id=TRACE_ID,
            span_id=SPAN_ID,
            turn_id="turn-42",
            step=4,
            session_id="session-9",
            task_id="task-7",
            source="memory_test",
        ):
            added = await controller.execute_command(
                "/memory add use pytest -q --scope project --type project "
                "--why regression --how run --valid-to 2099-01-01T00:00:00+00:00")
            assert "已写入" in added.output[0]
            entry = store.list(scopes=("project",))[0]
            listed = await controller.execute_command("/memory list project")
            assert entry.id in "\n".join(listed.output)
            forgotten = await controller.execute_command(
                f"/memory forget {entry.id}")
            assert "已删除" in forgotten.output[0]
            return entry.id

    entry_id = asyncio.run(scenario())
    records = recorder.store.records()
    write = next(item for item in records if item.action == "added")
    assert write.record_type == "memory_operation"
    assert write.schema_version == 1
    assert write.operation == "write"
    assert write.source == "manual"
    assert write.confidence == 0.5
    assert write.ttl_seconds is not None and write.ttl_seconds > 0
    assert write.valid_to == "2099-01-01T00:00:00+00:00"
    assert write.trace_id == TRACE_ID
    assert write.span_id == SPAN_ID
    assert write.turn_id == "turn-42"
    assert write.step == 4
    assert write.session_id == "session-9"
    assert write.task_id == "task-7"

    read = next(
        item for item in records
        if item.operation == "read" and item.read_kind == "command_list")
    assert entry_id in read.related_ids
    assert read.trace_id == TRACE_ID
    assert read.step == 4
    assert read.turn_id == "turn-42"
    assert read.result_count == 1

    deleted = [item for item in records if item.operation == "delete"]
    assert deleted
    assert all(item.trace_id == TRACE_ID and item.step == 4 for item in deleted)
    assert any(item.action == "deleted" for item in deleted)
    traced_actions = {item.action for item in recorder.store.trace(entry_id)}
    assert {"added", "read", "deleted"} <= traced_actions

    written_events = [item for item in events if isinstance(item, MemoryWritten)]
    assert written_events
    event = written_events[0]
    assert event.source == "manual"
    assert event.confidence == 0.5
    assert event.ttl_seconds is not None and event.ttl_seconds > 0
    assert event.valid_to == "2099-01-01T00:00:00+00:00"
    assert event.trace_id == TRACE_ID
    assert event.step == 4
    assert event.turn_id == "turn-42"

    raw = (store.memory_dir / "lineage.jsonl").read_text(encoding="utf-8")
    assert "use pytest -q" not in raw
    assert "memory body" not in raw


def test_memory_search_tool_records_structured_read_with_trace_step(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    recorder = MemoryLineageRecorder(store.memory_dir / "lineage.jsonl")
    store.attach_memory_operation_recorder(recorder)
    store.add("use pytest for verification", scope="project")
    tool = MemorySearchTool(store)
    context = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(session_id="session-9", turn_id="turn-42"),
    )
    with execution_trace_context(
        trace_id=TRACE_ID,
        span_id=SPAN_ID,
        turn_id="turn-42",
        step=7,
        session_id="session-9",
        source="agent_turn",
    ):
        asyncio.run(tool.execute({"query": "pytest"}, context))

    records = MemoryLineageStore(store.memory_dir / "lineage.jsonl").records()
    read = next(
        item for item in records
        if item.operation == "read" and item.read_kind == "tool_search")
    assert read.source == "memory_search"
    assert read.trace_id == TRACE_ID
    assert read.step == 7
    assert read.turn_id == "turn-42"
    assert read.query_chars == len("pytest")
    assert read.query_digest
    assert "pytest" not in (store.memory_dir / "lineage.jsonl").read_text(
        encoding="utf-8")
