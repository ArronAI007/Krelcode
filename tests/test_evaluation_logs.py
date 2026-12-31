"""Structured evaluation logs: sink, event projection, handler and Web UI query."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from krelcode.core.events import RunStarted
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.redact import SecretRedactor
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability import ObservabilitySink
from krelcode.observability.journal import LocalLogSink
from krelcode.observability.models import (
    EventEnvelope,
    RunManifest,
    StructuredLogHandler,
    log_records_from_event,
)


def _manifest(tmp_path: Path, run_id: str = "run-logs") -> RunManifest:
    return RunManifest(
        run_id=run_id,
        started_at=100.0,
        workspace_root=str(tmp_path),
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
