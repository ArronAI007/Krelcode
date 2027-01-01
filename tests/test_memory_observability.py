"""Memory operations are first-class structured observability records."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from pathlib import Path

import pytest

from krelcode.core.context_events import MemoryWritten
from krelcode.core.events import EventBus, RunFinished
from krelcode.core.redact import SecretRedactor
from krelcode.core.trace_spans import execution_trace_context
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.state.session.controller import SessionController
from krelcode.state.session.memory import MemoryRevisionConflict, MemoryStore
from krelcode.state.session.memory_context import record_memory_failure
from krelcode.state.session.memory_dream import (
    MemoryDreamCoordinator,
    MemoryDreamScheduler,
    MemoryDreamStore,
)
from krelcode.state.session.memory_lifecycle import (
    MemoryLifecyclePolicy,
    MemoryLifecycleReaper,
)
from krelcode.observability.journal import ObservabilitySink
from krelcode.observability.metric_export import InMemoryMetricExporter
from krelcode.observability.models import RunManifest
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


def test_memory_forget_purges_residual_artifacts_and_records_manifest(
    tmp_path: Path,
) -> None:
    loop, store, recorder, _events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)
    entry = store.add(
        "sensitive project detail 42",
        scope="project",
        confidence=0.9,
    )
    unrelated = store.add(
        "unrelated project detail 7",
        scope="project",
    )
    memory_dir = store.memory_dir
    (memory_dir / "candidates.jsonl").write_text(
        "\n".join(json.dumps({
            "id": "memcand-1",
            "text": entry.text,
            "existing_memory_id": entry.id,
            "digest": "entry-digest",
        }) for _ in [0]) + "\n",
        encoding="utf-8",
    )
    (memory_dir / "dream.jsonl").write_text(
        json.dumps({
            "id": "dream-1",
            "kind": "merge_duplicates",
            "title": "merge",
            "rationale": entry.text,
            "proposed_text": entry.text,
            "memory_ids": [entry.id],
        }) + "\n",
        encoding="utf-8",
    )
    exports_dir = tmp_path / ".krelcode" / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    export_path = exports_dir / "memory-20260101-000000.md"
    export_path.write_text(
        f"# Memory\n\n{entry.text}\n\n{unrelated.text}\n",
        encoding="utf-8",
    )
    backup_path = memory_dir / "entries.jsonl.bak-20260101-000000"
    backup_path.write_text(
        "\n".join(json.dumps(item.as_record(), ensure_ascii=False) for item in (entry, unrelated))
        + "\n",
        encoding="utf-8",
    )

    async def scenario() -> str:
        with execution_trace_context(
            trace_id=TRACE_ID,
            span_id=SPAN_ID,
            turn_id="turn-8",
            step=5,
            session_id="session-9",
            source="memory_test",
        ):
            result = await controller.execute_command(
                f"/memory forget {entry.id} --reason privacy")
            return "\n".join(result.output)

    output = asyncio.run(scenario())
    assert "已删除" in output
    assert "purge:" in output
    assert entry.id not in {item.id for item in store.list(limit=0)}
    assert [item.id for item in store.list(limit=0)] == [unrelated.id]
    assert store.tombstone_registry.contains_id(entry.id)
    assert "sensitive project detail 42" not in (
        memory_dir / "candidates.jsonl").read_text(encoding="utf-8")
    assert "sensitive project detail 42" not in (
        memory_dir / "dream.jsonl").read_text(encoding="utf-8")
    export_text = export_path.read_text(encoding="utf-8")
    assert "sensitive project detail 42" not in export_text
    assert unrelated.text in export_text
    backup_text = backup_path.read_text(encoding="utf-8")
    assert "sensitive project detail 42" not in backup_text
    assert unrelated.text in backup_text

    records = recorder.store.records()
    deleted = next(
        item for item in records
        if item.action == "deleted"
        and item.metadata.get("deletion_manifest")
    )
    manifest = deleted.metadata["deletion_manifest"]
    assert isinstance(manifest, dict)
    assert manifest["deletion_id"].startswith("memdel-")
    assert manifest["mode"] == "hard_delete"
    assert manifest["status"] == "completed"
    assert manifest["residual_stores"] == [
        "session_history", "context_checkpoints", "workspace_snapshots"]
    purge = manifest["purge"]
    assert isinstance(purge, dict)
    assert purge["candidates_removed"] == 1
    assert purge["dream_redacted"] == 1
    assert purge["exports_redacted"] == 1
    assert purge["backup_records_removed"] == 1
    assert deleted.trace_id == TRACE_ID
    assert deleted.step == 5
    assert deleted.turn_id == "turn-8"


def test_memory_forget_dry_run_and_quarantine_preserve_restore_path(
    tmp_path: Path,
) -> None:
    loop, store, recorder, _events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)
    entry = store.add("quarantine candidate memory", scope="project")

    planned = asyncio.run(controller.execute_command(
        f"/memory forget {entry.id} --dry-run"))
    assert "dry-run" in planned.output[0]
    assert [item.id for item in store.list(limit=0)] == [entry.id]
    assert not store.tombstone_registry.contains_id(entry.id)

    quarantined = asyncio.run(controller.execute_command(
        f"/memory forget {entry.id} --mode quarantine"))
    assert "已隔离" in quarantined.output[0]
    assert not store.tombstone_registry.contains_id(entry.id)
    inactive = store.list(limit=0, include_inactive=True)
    assert [item.id for item in inactive] == [entry.id]
    assert inactive[0].lifecycle_status.value == "quarantined"
    assert store.search("quarantine candidate") == ()
    assert store.render_context() == ""

    restored = store.restore(entry.id)
    assert restored is not None
    assert [item.id for item in store.list(limit=0)] == [entry.id]
    records = recorder.store.records()
    assert any(
        item.action == "quarantined"
        and item.operation == "governance"
        and item.metadata.get("deletion_manifest")
        for item in records
    )


def test_memory_reap_command_is_dry_run_and_fail_visible(
    tmp_path: Path,
) -> None:
    loop, store, _recorder, _events = _loop_and_store(tmp_path)
    store.add("temporary note", scope="session")
    controller = SessionController(loop, workspace_root=tmp_path)
    result = asyncio.run(controller.execute_command(
        "/memory reap --dry-run --scope session"))
    output = "\n".join(result.output)
    assert "dry_run=true" in output
    assert "processed=" in output
    assert store.list(limit=0, scopes=("session",))


def test_blocked_write_is_recorded_as_first_class_failure(
    tmp_path: Path,
) -> None:
    loop, store, recorder, _events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)
    entry = store.add("remember only once", scope="project")
    assert asyncio.run(controller.execute_command(
        f"/memory forget {entry.id}")) is not None

    async def scenario() -> str:
        with execution_trace_context(
            trace_id=TRACE_ID,
            span_id=SPAN_ID,
            turn_id="turn-9",
            step=6,
            session_id="session-9",
            source="memory_test",
        ):
            result = await controller.execute_command(
                "/memory add remember only once --scope project")
            return "\n".join(result.output)

    output = asyncio.run(scenario())
    assert "写入失败" in output
    records = recorder.store.records()
    failure = next(
        item for item in records
        if item.action == "write_blocked"
        and item.operation == "write"
    )
    assert failure.trace_id == TRACE_ID
    assert failure.step == 6
    assert failure.turn_id == "turn-9"
    assert failure.metadata["status"] == "write_blocked"
    assert failure.metadata["error_type"] == "MemoryTombstoneBlocked"
    assert "remember only once" not in (store.memory_dir / "lineage.jsonl").read_text(
        encoding="utf-8")


def test_memory_operations_api_and_store_filters(
    tmp_path: Path,
    monkeypatch,
) -> None:
    loop, store, recorder, _events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)

    async def scenario() -> str:
        with execution_trace_context(
            trace_id=TRACE_ID,
            span_id=SPAN_ID,
            turn_id="turn-ops",
            step=2,
            session_id="session-ops",
            task_id="task-ops",
            source="memory_test",
        ):
            added = await controller.execute_command(
                "/memory add ops ledger memory --scope project")
            assert "已写入" in added.output[0]
            entry = store.list(scopes=("project",))[0]
            await controller.execute_command("/memory list project")
            await controller.execute_command(f"/memory forget {entry.id}")
            return entry.id

    entry_id = asyncio.run(scenario())
    dashboard = DashboardStore(tmp_path)
    writes = dashboard.memory_operations(
        session_id="session-ops", operation="write")
    assert writes["total"] >= 1
    assert writes["operations"][0]["operation"] == "write"
    assert writes["operations"][0]["trace_id"] == TRACE_ID
    assert writes["operations"][0]["turn_id"] == "turn-ops"
    assert writes["metadata"]["content_free"] is True
    reads = dashboard.memory_operations(
        memory_id=entry_id, operation="read")
    assert reads["total"] >= 1
    assert reads["operations"][0]["read_kind"] == "command_list"
    assert writes["summary"]["by_operation"].get("write", 0) >= 1
    assert writes["summary"]["failures"] == 0
    assert writes["summary"]["trace_linked"] >= 1
    assert "lifecycle_by_action" in writes["summary"]
    assert "lifecycle_failures" in writes["summary"]
    ordered = dashboard.memory_operations(
        trace_id=TRACE_ID, order="asc", limit=10)
    assert len(ordered["operations"]) <= 10
    assert ordered["order"] == "asc"

    user_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(user_home))
    user_ledger = user_home / ".krelcode" / "memory" / "lineage.jsonl"
    user_ledger.parent.mkdir(parents=True, exist_ok=True)
    user_ledger.write_text(json.dumps({
        "schema_version": 1,
        "record_type": "memory_operation",
        "event_id": "memlin-user-global",
        "at": "2099-01-01T00:00:00+00:00",
        "action": "added",
        "operation": "write",
        "subject_id": "user-memory-1",
        "memory_id": "user-memory-1",
        "scope": "user",
        "source": "manual",
        "trace_id": TRACE_ID,
        "step": 1,
        "metadata": {"status": "ok"},
    }) + "\n", encoding="utf-8")
    without_user = dashboard.memory_operations(operation="write")
    assert all(
        item.get("event_id") != "memlin-user-global"
        for item in without_user["operations"]
    )
    with_user = dashboard.memory_operations(
        operation="write", include_user=True)
    assert any(
        item.get("event_id") == "memlin-user-global"
        for item in with_user["operations"]
    )
    assert with_user["filters"]["include_user"] is True

    server = DashboardHTTPServer(("127.0.0.1", 0), dashboard, "TOKEN")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(
            f"{base}/api/v1/memory-operations?session_id=session-ops"
            f"&operation=delete&token=TOKEN",
            timeout=5,
        ) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["total"] >= 1
        assert body["operations"][0]["operation"] == "delete"
        assert body["operations"][0]["status"] == "ok"
        assert body["metadata"]["read_only_projection"] is True
        assert body["summary"]["by_operation"].get("delete", 0) >= 1
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_idle_memory_scheduler_runs_lifecycle_reap_without_dream(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    entry = store.add("event preference", scope="session")
    coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(tmp_path))
    bus = EventBus()
    scheduler = MemoryDreamScheduler(
        coordinator,
        bus=bus,
        idle_seconds=1.0,
        run_dream=False,
        reap_enabled=True,
        reap_policy=MemoryLifecyclePolicy(
            event_preference_decay_after_seconds=0,
            event_preference_archive_after_seconds=0,
        ),
    )

    async def scenario() -> None:
        await bus.emit(RunFinished("done"))
        await asyncio.sleep(1.2)
        await scheduler.close()

    asyncio.run(scenario())
    frozen = store.list(limit=0, include_inactive=True)
    assert [item.id for item in frozen] == [entry.id]
    assert frozen[0].lifecycle_status.value == "archived"
    assert coordinator.dream_store.list(limit=0) == ()
    result = scheduler.last_reap_result
    assert result is not None
    archived = getattr(result, "archived", ())
    assert archived == (entry.id,)
    state_path = tmp_path / ".krelcode" / "memory" / "lifecycle-state.json"
    assert state_path.is_file()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["archived"] == [entry.id]
    assert state["counts"]["archived"] == 1
    api = DashboardStore(tmp_path).memory_operations()
    assert api["reaper"]["archived"] == [entry.id]


def test_user_scope_operations_mirror_to_global_user_ledger(
    tmp_path: Path,
) -> None:
    loop = AgentLoop(
        llm=MockProvider(scripted=["ok"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    store = MemoryStore(
        tmp_path,
        user_path=tmp_path / "user-home" / ".krelcode" / "memory" / "entries.jsonl",
    )
    loop.memory_store = store
    project_path = store.memory_dir / "lineage.jsonl"
    user_path = store.user_memory_dir / "lineage.jsonl"
    recorder = MemoryLineageRecorder(project_path, user_path=user_path)
    store.attach_memory_operation_recorder(recorder)
    loop.bus.subscribe(recorder.on_event)
    controller = SessionController(loop, workspace_root=tmp_path)

    async def scenario() -> str:
        with execution_trace_context(
            trace_id=TRACE_ID,
            span_id=SPAN_ID,
            turn_id="turn-user",
            step=3,
            session_id="session-user",
            source="memory_test",
        ):
            await controller.execute_command(
                "/memory add prefer tabs --scope user")
            entry = store.list(scopes=("user",))[0]
            await controller.execute_command("/memory list user")
            return entry.id

    entry_id = asyncio.run(scenario())
    project_records = MemoryLineageStore(project_path).records()
    user_records = MemoryLineageStore(user_path).records()
    assert any(
        item.memory_id == entry_id and item.operation == "write"
        and item.scope == "user"
        for item in project_records
    )
    assert any(
        item.memory_id == entry_id and item.operation == "write"
        and item.scope == "user"
        for item in user_records
    )
    assert any(
        item.operation == "read" and item.scope == "user"
        and entry_id in item.related_ids
        for item in user_records
    )
    trace_output = "\n".join(asyncio.run(
        controller.execute_command(f"/memory trace {entry_id}")).output)
    assert entry_id in trace_output
    assert "added" in trace_output


def test_reaper_failure_is_recorded_in_memory_ledger(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    recorder = MemoryLineageRecorder(store.memory_dir / "lineage.jsonl")
    store.attach_memory_operation_recorder(recorder)
    entry = store.add("stale event preference", scope="session")
    monkeypatch.setattr(
        store, "apply_lifecycle",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")))
    policy = MemoryLifecyclePolicy(
        event_preference_decay_after_seconds=0,
        event_preference_archive_after_seconds=0,
    )
    result = MemoryLifecycleReaper(store, policy=policy).reap()
    assert result.errors
    records = MemoryLineageStore(store.memory_dir / "lineage.jsonl").records()
    failure = next(
        item for item in records
        if item.memory_id == entry.id
        and item.action == "write_failed"
        and item.source == "memory_lifecycle"
    )
    assert failure.operation == "write"
    assert failure.metadata["error_type"] == "OSError"
    assert failure.metadata["status"] == "write_failed"
    assert failure.trace_id


def test_memory_forget_residual_purge_partial_failure_is_visible(
    tmp_path: Path,
) -> None:
    loop, store, recorder, _events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)
    entry = store.add("partial purge item", scope="project")
    exports_dir = tmp_path / ".krelcode" / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    # A directory named like an export makes the purge scanner fail on it.
    (exports_dir / "memory-bad.md").mkdir()

    result = asyncio.run(controller.execute_command(
        f"/memory forget {entry.id} --reason partial"))
    assert "已删除" in result.output[0]
    records = recorder.store.records()
    deleted = next(
        item for item in records
        if item.action == "deleted"
        and item.metadata.get("deletion_manifest")
    )
    manifest = deleted.metadata["deletion_manifest"]
    assert isinstance(manifest, dict)
    assert manifest["status"] == "partial"
    purge = manifest["purge"]
    assert isinstance(purge, dict)
    assert purge["errors"]
    assert entry.id not in {item.id for item in store.list(limit=0)}


def test_memory_operation_counters_emit_through_metric_exporter(
    tmp_path: Path,
) -> None:
    exporter = InMemoryMetricExporter()
    sink = ObservabilitySink(
        tmp_path,
        RunManifest(
            run_id="run-memory-metrics",
            started_at=1.0,
            workspace_root=str(tmp_path),
            code_version="test",
            provider="mock",
            model="mock",
            run_mode="test",
            permission_mode="default",
            config_hash="c",
            tool_catalog_hash="t",
        ),
        SecretRedactor(),
        metric_exporter=exporter,
    )
    sink.record_memory_operation(operation="read", outcome="ok")
    sink.record_memory_operation(operation="write", outcome="ok")
    sink.record_memory_operation(operation="delete", outcome="ok")
    sink.record_memory_operation(operation="write", outcome="write_blocked")
    assert exporter.counter_value(
        "krelcode.memory.operations.read", {"outcome": "ok"}) == 1.0
    assert exporter.counter_value(
        "krelcode.memory.operations.write", {"outcome": "ok"}) == 1.0
    assert exporter.counter_value(
        "krelcode.memory.operations.delete", {"outcome": "ok"}) == 1.0
    assert exporter.counter_value(
        "krelcode.memory.operations.failures",
        {"outcome": "write_blocked"}) == 1.0


def test_memory_forget_reports_residual_scan_and_scrubs_history(
    tmp_path: Path,
) -> None:
    loop, store, recorder, _events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)
    entry = store.add("sensitive historical detail", scope="project")
    sessions_dir = tmp_path / ".krelcode" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_file = sessions_dir / "session-1.jsonl"
    session_file.write_text(json.dumps({
        "type": "entry",
        "entry_id": "entry-1",
        "message": {"role": "user", "content": entry.text},
    }) + "\n", encoding="utf-8")
    checkpoints_dir = tmp_path / ".krelcode" / "context-checkpoints"
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_file = checkpoints_dir / "cp-1.json"
    checkpoint_file.write_text(json.dumps({
        "checkpoint_id": "cp-1",
        "summary": entry.text,
    }), encoding="utf-8")

    planned = asyncio.run(controller.execute_command(
        f"/memory forget {entry.id} --dry-run"))
    planned_output = "\n".join(planned.output)
    assert "cascade:" in planned_output
    assert "residual_scan:" in planned_output
    assert "hit_files=2" in planned_output
    assert entry.id in {item.id for item in store.list(limit=0)}
    assert entry.text in session_file.read_text(encoding="utf-8")
    assert entry.text in checkpoint_file.read_text(encoding="utf-8")

    removed = asyncio.run(controller.execute_command(
        f"/memory forget {entry.id} --scrub-residuals"))
    assert "已删除" in removed.output[0]
    assert entry.text not in session_file.read_text(encoding="utf-8")
    assert entry.text not in checkpoint_file.read_text(encoding="utf-8")
    assert "[REDACTED: memory forgotten]" in session_file.read_text(
        encoding="utf-8")
    records = recorder.store.records()
    deleted = next(
        item for item in records
        if item.action == "deleted"
        and item.metadata.get("deletion_manifest")
    )
    manifest = deleted.metadata["deletion_manifest"]
    assert isinstance(manifest, dict)
    assert manifest["scrub_residuals"] is True
    scan = manifest["residual_scan"]
    assert isinstance(scan, dict)
    assert scan["scanned_files"] == 2
    assert scan["hit_files"] == 2
    assert scan["hits"] == 2
    assert scan["scrubbed_files"] == 2
    assert len(scan["files"]) == 2


def test_revision_conflict_and_refresh_failure_injection(
    tmp_path: Path,
    monkeypatch,
) -> None:
    loop, store, recorder, _events = _loop_and_store(tmp_path)
    controller = SessionController(loop, workspace_root=tmp_path)
    with pytest.raises(MemoryRevisionConflict) as exc_info:
        store.add("revision conflict item", scope="project", expected_revision=99)
    record_memory_failure(
        store,
        operation="write",
        action="write_failed",
        error=exc_info.value,
        memory_id="memory-conflict",
        scope="project",
    )
    conflict = recorder.store.records()[-1]
    assert conflict.action == "write_failed"
    assert conflict.metadata["error_type"] == "MemoryRevisionConflict"

    def _fail_refresh(*_args, **_kwargs):
        raise OSError("view refresh failed")

    loop.memory_store = store
    monkeypatch.setattr(store, "refresh_index_views", _fail_refresh)
    monkeypatch.setattr(store, "refresh_topic_for_entry", _fail_refresh)
    added = asyncio.run(controller.execute_command(
        "/memory add best effort view item --scope project"))
    assert "已写入" in added.output[0]
    assert any(item.text == "best effort view item" for item in store.list(limit=0))
    assert any(
        item.action == "added" and item.source == "manual"
        for item in recorder.store.records()
    )
