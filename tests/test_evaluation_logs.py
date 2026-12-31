"""Structured evaluation logs: sink, event projection, handler and Web UI query."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from krelcode.core.events import (
    LLMResponseReceived,
    RunStarted,
    ToolCallCompleted,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.redact import SecretRedactor
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability import ObservabilitySink
from krelcode.observability.journal import (
    LocalLogSink,
    StructuredLogHandler,
)
from krelcode.contracts.observability_metrics import LogRecord
from krelcode.observability.models import (
    EventEnvelope,
    RunManifest,
    interaction_log_records,
    log_records_from_event,
)


def _manifest(
    tmp_path: Path,
    run_id: str = "run-logs",
    session_id: str = "",
) -> RunManifest:
    return RunManifest(
        run_id=run_id,
        started_at=100.0,
        workspace_root=str(tmp_path),
        session_id=session_id,
        code_version="1",
        provider="openai",
        model="gpt-5",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    )


def test_local_log_sink_records_filters_and_redacts(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    sink = LocalLogSink(
        layout.observability_logs,
        redactor=SecretRedactor(["super-secret-token"]),
    )
    sink.record(
        severity="warning",
        message="token super-secret-token rejected",
        source="runtime",
        run_id="run-1",
        trace_id="a" * 32,
        agent_id="agent-1",
        attributes={"detail": "super-secret-token"},
    )
    sink.record(
        severity="error",
        message="request failed",
        source="runtime",
        run_id="run-2",
    )
    records = sink.list(limit=10)
    assert len(records) == 2
    assert records[0].severity.value == "error"
    assert records[1].severity.value == "warning"
    assert "super-secret-token" not in records[1].message
    assert "super-secret-token" not in str(records[1].attributes)
    assert sink.list(run_id="run-1")[0].severity.value == "warning"
    assert sink.list(severity_min="error")[0].run_id == "run-2"
    assert sink.list(query_text="failed")[0].message == "request failed"


def test_structured_log_handler_captures_python_logging(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    sink = LocalLogSink(layout.observability_logs)
    logger = logging.getLogger("krelcode.test.evaluation.logs")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = StructuredLogHandler(sink)
    logger.addHandler(handler)
    try:
        logger.warning(
            "quota budget overage",
            extra={
                "run_id": "run-9",
                "trace_id": "b" * 32,
                "span_id": "c" * 16,
                "agent_id": "agent-9",
            },
        )
    finally:
        logger.removeHandler(handler)
    records = sink.list(source="python_logging")
    assert len(records) == 1
    record = records[0]
    assert record.severity.value == "warning"
    assert record.message == "quota budget overage"
    assert record.logger == "krelcode.test.evaluation.logs"
    assert record.run_id == "run-9"
    assert record.agent_id == "agent-9"
    assert record.trace_id == "b" * 32


def test_event_log_projection_and_dashboard_fallback(tmp_path: Path) -> None:
    tool_error = EventEnvelope(
        run_id="run-logs",
        sequence=3,
        timestamp=103.0,
        kind="tool",
        name="tool_call_completed",
        trace_id="d" * 32,
        span_id="e" * 16,
        payload={
            "is_error": True,
            "tool_call": {"name": "run_command"},
            "execution": {
                "status": "failure",
                "error_category": "timeout",
                "duration_ms": 1200,
            },
            "agent_id": "agent-1",
            "task_id": "task-1",
        },
    )
    records = log_records_from_event(tool_error)
    assert len(records) == 1
    record = records[0]
    assert record.severity.value == "error"
    assert record.source == "observability_event"
    assert "run_command failed" in record.message
    assert record.attributes["tool_name"] == "run_command"
    assert record.attributes["execution_error_category"] == "timeout"
    assert record.agent_id == "agent-1"
    assert record.task_id == "task-1"
    completed = EventEnvelope(
        run_id="run-logs",
        sequence=4,
        timestamp=104.0,
        kind="model",
        name="llm_attempt_completed",
        payload={"provider": "openai", "model": "gpt-5", "outcome": "completed"},
    )
    assert log_records_from_event(completed) == ()

    layout = WorkspaceLayout.for_workspace(tmp_path)
    run_dir = layout.observability_runs / "run-logs"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps(_manifest(tmp_path).to_dict()), encoding="utf-8")
    envelopes = (
        EventEnvelope(
            run_id="run-logs",
            sequence=1,
            timestamp=100.0,
            kind="run",
            name="run_started",
            payload={"task_id": "task-1"},
        ),
        tool_error,
    )
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item.to_dict()) for item in envelopes) + "\n",
        encoding="utf-8",
    )
    logs = DashboardStore(tmp_path).logs(run_id="run-logs")
    assert len(logs) == 2
    assert logs[0]["severity"] == "error"
    assert logs[0]["message"].startswith("tool run_command failed")
    assert logs[1]["severity"] == "info"
    assert DashboardStore(tmp_path).logs(severity_min="error", query_text="run_command")[0]["source"] == "observability_event"


def test_observability_sink_persists_event_derived_logs(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    sink = LocalLogSink(layout.observability_logs, redactor=SecretRedactor())
    observability = ObservabilitySink(
        tmp_path,
        _manifest(tmp_path),
        SecretRedactor(),
        log_sink=sink,
    )

    async def run() -> None:
        await observability.start()
        await observability.submit(RunStarted(
            "hello",
            task_id="task-sink",
            agent_contract={},
        ))
        await observability.close()

    asyncio.run(run())
    records = sink.list(source="observability_event")
    assert records
    assert records[-1].message == "run started task=task-sink"
    assert records[-1].severity.value == "info"
    assert records[-1].task_id == "task-sink"


def test_llm_interaction_log_captures_full_prompt_and_completion() -> None:
    event = LLMResponseReceived(
        message=Message.assistant("final completion text"),
        usage={"input_tokens": 12, "output_tokens": 7},
        call_id="call-1",
        attempt_id="attempt-1",
        task_id="task-1",
        business_task_id="task-1",
        turn_id="turn-1",
        step=2,
        provider="openai",
        model="gpt-5",
        request_messages=(
            Message.system("system prompt full"),
            Message.user("user prompt full"),
            Message.assistant(
                "previous turn",
                [ToolCall("tool-1", "read_file", {"path": "a.py"})],
            ),
            Message.tool_result(
                "tool-1", "file body", tool_name="read_file",
                is_error=False),
        ),
        request_tools=(
            {
                "name": "read_file",
                "description": "read a file",
                "parameters": {"type": "object"},
            },
        ),
        trace_id="a" * 32,
        span_id="b" * 16,
        source_timestamp=120.0,
    )
    records = interaction_log_records(event, run_id="run-llm")
    assert len(records) == 1
    record = records[0]
    assert record.source == "llm_interaction"
    assert record.logger == "krelcode.llm.interaction"
    assert record.severity.value == "info"
    assert record.run_id == "run-llm"
    assert record.task_id == "task-1"
    assert record.trace_id == "a" * 32
    assert record.span_id == "b" * 16
    assert record.step == 2
    attrs = record.attributes
    messages = attrs["prompt_messages"]
    assert isinstance(messages, list)
    assert [item["role"] for item in messages] == [
        "system", "user", "assistant", "tool",
    ]
    assert messages[0]["content"] == "system prompt full"
    assert messages[1]["content"] == "user prompt full"
    assert messages[2]["tool_calls"][0]["arguments"] == {"path": "a.py"}
    assert messages[3]["content"] == "file body"
    assert attrs["prompt_tools"][0]["name"] == "read_file"
    assert attrs["completion_text"] == "final completion text"
    assert attrs["completion_message"]["content"] == "final completion text"
    assert attrs["usage"] == {"input_tokens": 12, "output_tokens": 7}


def test_tool_execution_log_captures_full_io_and_side_effects() -> None:
    event = ToolCallCompleted(
        ToolCall(
            "call-db",
            "migration_validate",
            {"database": "prod", "migration": "001", "dry_run": False},
        ),
        "inline-truncated output",
        False,
        data={"changed_tables": ["users"], "rows_affected": 42},
        diagnostics={"l1_retried": True, "l1_retry_attempts": 2},
        execution={
            "action_id": "action-db",
            "runtime": "local",
            "status": "success",
            "side_effect_observed": True,
            "environment": {"database": "prod", "schema": "public"},
            "artifact_refs": ["artifact-1"],
            "evidence_digest": "digest-1",
            "evidence_keys": ["sql"],
            "duration_ms": 123,
        },
        full_content="full tool output with all rows",
        task_id="task-db",
        agent_id="agent-db",
        trace_id="c" * 32,
        span_id="d" * 16,
        source_timestamp=130.0,
    )
    records = interaction_log_records(event, run_id="run-tool")
    assert len(records) == 1
    record = records[0]
    assert record.source == "tool_execution"
    assert record.logger == "krelcode.tool.execution"
    assert record.severity.value == "info"
    assert record.task_id == "task-db"
    assert record.agent_id == "agent-db"
    assert record.span_id == "d" * 16
    attrs = record.attributes
    assert attrs["input"] == {
        "database": "prod", "migration": "001", "dry_run": False,
    }
    assert attrs["output"] == "full tool output with all rows"
    assert attrs["data"] == {
        "changed_tables": ["users"], "rows_affected": 42,
    }
    side_effects = attrs["side_effects"]
    assert isinstance(side_effects, dict)
    assert side_effects["observed"] is True
    assert side_effects["environment"] == {
        "database": "prod", "schema": "public",
    }
    assert side_effects["artifact_refs"] == ["artifact-1"]
    assert side_effects["data"] == {
        "changed_tables": ["users"], "rows_affected": 42,
    }
    assert attrs["execution"]["status"] == "success"
    assert attrs["diagnostics"]["l1_retried"] is True


def test_observability_sink_persists_full_llm_interaction_log(
    tmp_path: Path,
) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    sink = LocalLogSink(layout.observability_logs, redactor=SecretRedactor())
    observability = ObservabilitySink(
        tmp_path,
        _manifest(tmp_path),
        SecretRedactor(),
        log_sink=sink,
    )

    async def run() -> None:
        await observability.start()
        await observability.submit(LLMResponseReceived(
            Message.assistant("done"),
            call_id="call-sink",
            attempt_id="attempt-sink",
            task_id="task-sink",
            provider="openai",
            model="gpt-5",
            request_messages=(
                Message.system("system full"),
                Message.user("user full"),
            ),
            request_tools=({"name": "write_file", "parameters": {}},),
            source_timestamp=150.0,
        ))
        await observability.close()

    asyncio.run(run())
    records = sink.list(source="llm_interaction")
    assert len(records) == 1
    attrs = records[0].attributes
    assert attrs["prompt_messages"][0]["content"] == "system full"
    assert attrs["prompt_messages"][1]["content"] == "user full"
    assert attrs["prompt_tools"][0]["name"] == "write_file"
    assert attrs["completion_text"] == "done"


def test_performance_subscriber_slow_is_warning_with_subscriber_detail() -> None:
    event = EventEnvelope(
        run_id="run-slow",
        sequence=1,
        timestamp=100.0,
        kind="error",
        name="error_classified",
        payload={
            "category": "performance",
            "code": "subscriber_slow",
            "message": "sync subscriber slow",
            "retryable": False,
            "details": {
                "subscriber": "observability",
                "detail": "5.120s > 5.000s",
            },
        },
    )
    records = log_records_from_event(event)
    assert len(records) == 1
    record = records[0]
    assert record.severity.value == "warning"
    assert "subscriber=observability" in record.message
    assert "5.120s > 5.000s" in record.message
    assert record.attributes["details_subscriber"] == "observability"
    assert record.attributes["details_detail"] == "5.120s > 5.000s"


def test_acceptance_logs_only_failures_use_status_not_missing_passed_field() -> None:
    passed = EventEnvelope(
        run_id="run-accept",
        sequence=1,
        timestamp=100.0,
        kind="run",
        name="acceptance_evaluated",
        payload={
            "acceptance": {
                "status": "passed",
                "checks": [
                    {"criterion": "tests", "passed": True, "reason": "ok"},
                ],
                "evidence": [{"kind": "test-result", "passed": True}],
            },
        },
    )
    assert log_records_from_event(passed) == ()

    failed = EventEnvelope(
        run_id="run-accept",
        sequence=2,
        timestamp=101.0,
        kind="run",
        name="acceptance_evaluated",
        payload={
            "acceptance": {
                "status": "failed",
                "reason": "deliverable missing",
                "checks": [
                    {
                        "criterion": "deliverable:report",
                        "passed": False,
                        "reason": "交付物不存在: report.json",
                    },
                ],
                "evidence": [],
            },
        },
    )
    records = log_records_from_event(failed)
    assert len(records) == 1
    record = records[0]
    assert record.severity.value == "warning"
    assert "acceptance failed" in record.message
    assert "deliverable missing" in record.message
    assert "deliverable:report" in record.message
    assert record.attributes["acceptance_status"] == "failed"
    assert record.attributes["acceptance_reason"] == "deliverable missing"
    assert record.attributes["acceptance_failed_checks"] == [
        {
            "criterion": "deliverable:report",
            "reason": "交付物不存在: report.json",
        },
    ]


def test_dashboard_logs_filter_by_session_and_legacy_events_fallback(
    tmp_path: Path,
) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    runs = (
        ("run-a", "session-a"),
        ("run-a2", "session-a"),
        ("run-b", "session-b"),
    )
    for index, (run_id, session_id) in enumerate(runs):
        run_dir = layout.observability_runs / run_id
        run_dir.mkdir(parents=True)
        manifest = _manifest(tmp_path, run_id=run_id, session_id=session_id)
        (run_dir / "manifest.json").write_text(
            json.dumps(manifest.to_dict()), encoding="utf-8")
        (run_dir / "events.jsonl").write_text(
            json.dumps(EventEnvelope(
                run_id=run_id,
                sequence=1,
                timestamp=100.0 + index,
                kind="run",
                name="run_started",
                payload={"task_id": f"task-{run_id}"},
            ).to_dict()) + "\n",
            encoding="utf-8",
        )
    sink = LocalLogSink(layout.observability_logs)
    for index, (run_id, _session_id) in enumerate(runs):
        sink.record(
            severity="info",
            message=f"{run_id} log",
            source="test",
            run_id=run_id,
            attributes={"bucket": index},
        )
    assert [item.run_id for item in sink.list(
        run_ids={"run-a", "run-a2"})] == ["run-a2", "run-a"]

    store = DashboardStore(tmp_path)
    assert [item["run_id"] for item in store.logs(run_id="run-a")] == ["run-a"]
    session_logs = store.logs(session_id="session-a")
    assert {item["run_id"] for item in session_logs} == {"run-a", "run-a2"}
    assert all("run-b" not in item["message"] for item in session_logs)
    assert store.logs(session_id="session-missing") == []

    layout.observability_logs.unlink()
    fallback = store.logs(session_id="session-a")
    assert {item["run_id"] for item in fallback} == {"run-a", "run-a2"}
    assert all(item["source"] == "observability_event" for item in fallback)


def test_log_order_is_strict_timestamp_with_file_tiebreak(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    sink = LocalLogSink(layout.observability_logs)
    for timestamp, message in (
        (200.0, "t200-first"),
        (100.0, "t100"),
        (200.0, "t200-second"),
        (300.0, "t300"),
    ):
        sink.append(LogRecord(
            timestamp=timestamp,
            severity="info",
            message=message,
            source="test",
            run_id="run-1",
        ))
    assert [item.message for item in sink.list(limit=10, order="asc")] == [
        "t100", "t200-first", "t200-second", "t300"]
    assert [item.message for item in sink.list(limit=10, order="desc")] == [
        "t300", "t200-second", "t200-first", "t100"]
    assert [item.message for item in sink.list(limit=2, order="asc")] == [
        "t100", "t200-first"]
    assert [item.message for item in sink.list(limit=2, order="desc")] == [
        "t300", "t200-second"]
    store = DashboardStore(tmp_path)
    assert [item["message"] for item in store.logs(
        run_id="run-1", order="asc")] == [
        "t100", "t200-first", "t200-second", "t300"]
    assert [item["message"] for item in store.logs(
        run_id="run-1", order="desc")] == [
        "t300", "t200-second", "t200-first", "t100"]
