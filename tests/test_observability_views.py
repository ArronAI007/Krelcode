"""View contracts, failure context, decision chain and tool chain projections."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

from krelcode.interfaces.webui.event_filters import (
    memory_operations_report,
    time_travel_report,
    view_metadata,
)
from krelcode.interfaces.webui.failure_bundle import (
    build_decision_chain_report,
    build_failure_context_report,
    build_tool_chain_report,
)
from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.semantic_trace import build_semantic_trace

TOKEN = "TEST-TOKEN-VIEWS"


def _ev(
    seq: int,
    name: str,
    kind: str,
    *,
    span_id: str = "",
    parent_span_id: str = "",
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "run_id": "run-views",
        "sequence": seq,
        "timestamp": 10.0 + seq,
        "event_id": f"e-{seq}",
        "trace_id": "t" * 32,
        "session_id": "session-views",
        "turn_id": "turn-1",
        "kind": kind,
        "name": name,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "payload": payload or {},
    }


def _events() -> list[dict[str, object]]:
    return [
        _ev(1, "run_started", "run", span_id="run", payload={"task_id": "task-1"}),
        _ev(2, "model_route_selected", "model", span_id="model", parent_span_id="run",
            payload={"model_route": {
                "candidates": ["fast", "deep"], "chosen": "deep",
                "why": "requires multi-step reasoning",
            }}),
        _ev(3, "tool_call_started", "tool", span_id="tool", parent_span_id="model",
            payload={"tool_call": {
                "id": "call-1", "name": "run_command",
                "arguments": {"command": "pytest", "api_key": "secret-value"},
            }}),
        _ev(4, "approval_requested", "approval", span_id="approval", parent_span_id="tool",
            payload={"request_id": "req-1", "tool_call": {"id": "call-1", "name": "run_command"},
                     "reason": "execute command"}),
        _ev(5, "approval_resolved", "approval", span_id="approval", parent_span_id="tool",
            payload={"request_id": "req-1", "decision": "approved"}),
        _ev(6, "security_decision_recorded", "security", span_id="security", parent_span_id="tool",
            payload={"tool_call_id": "call-1",
                     "security": {"decision": "allow", "reason": "sandboxed", "policy": "default"}}),
        _ev(7, "tool_call_completed", "tool", span_id="tool", parent_span_id="model",
            payload={"tool_call": {"id": "call-1", "name": "run_command"},
                     "is_error": True, "content_chars": 12,
                     "execution": {"status": "failed", "error_category": "timeout",
                                   "started_at": 13.0, "ended_at": 14.5,
                                   "side_effect_observed": True,
                                   "side_effect_status": "unknown"},
                     "diagnostics": {"error_kind": "timeout"}}),
        _ev(8, "run_failed", "run", span_id="run",
            payload={"reason": "tool timeout", "error": "timeout"}),
    ]


def test_view_metadata_contract_fields() -> None:
    view = view_metadata(
        view_kind="derived", schema_version="x-v1", source="test",
        event_cursor=7, event_count=8, truncated=True, derived=True, lossy=True,
        filters={"run_id": "r"})
    assert view["view_kind"] == "derived"
    assert view["schema_version"] == "x-v1"
    assert view["authoritative"] is False
    assert view["truncated"] is True
    assert view["event_cursor"] == 7
    assert view["filters"] == {"run_id": "r"}
    trace_view = build_semantic_trace([]).to_dict()["view"]
    assert trace_view["view_kind"] == "canonical"
    assert trace_view["authoritative"] is True
    # Empty time-travel report still carries an explicit view contract.
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        report = time_travel_report(Path(tmp), run_id="missing")
        assert report["view"]["view_kind"] == "canonical"


def test_failure_context_projects_causal_window_and_redacts_payloads() -> None:
    events = _events()
    report = build_failure_context_report(events, run_id="run-views", before=3, after=1)
    assert report["found"] is True
    assert report["failure"]["name"] == "tool_call_completed"
    assert report["failure"]["sequence"] == 7
    assert report["window"]["truncated"] is True
    assert [item["span_id"] for item in report["causal_chain"]] == ["run", "model", "tool"]
    window = report["events"]
    assert window[0]["sequence"] >= 4
    assert window[-1]["sequence"] == 8
    serialized = json.dumps(report)
    assert "secret-value" not in serialized
    assert report["view"]["view_kind"] == "lossy"
    assert report["view"]["lossy"] is True
    assert report["view"]["event_cursor"] == 8

    no_failure = build_failure_context_report(events[:2], run_id="run-views")
    assert no_failure["found"] is False
    assert no_failure["failure"] is None


def test_tool_chain_and_decision_chain_projections() -> None:
    events = _events()
    tools = build_tool_chain_report(events, run_id="run-views")
    assert tools["count"] == 1
    tool = tools["tools"][0]
    assert tool["tool_call_id"] == "call-1"
    assert tool["tool_name"] == "run_command"
    assert tool["status"] == "error"
    assert tool["is_error"] is True
    assert tool["side_effect_observed"] is True
    assert tool["side_effect_status"] == "unknown"
    assert tool["latency_ms"] == 1500.0
    assert len(tool["approvals"]) == 2
    assert len(tool["decisions"]) == 1
    assert "secret-value" not in json.dumps(tools)
    assert tools["view"]["schema_version"] == "tool-chain-v1"

    decisions = build_decision_chain_report(events, run_id="run-views")
    assert decisions["count"] >= 4
    by_kind = {item["kind"]: item for item in decisions["decisions"]}
    route = by_kind["model_route"]
    assert route["chosen"] == "deep"
    assert route["candidates"] == ["fast", "deep"]
    assert route["reason"] == "requires multi-step reasoning"
    assert by_kind["security_guardrail"]["chosen"] == "allow"
    assert by_kind["hitl"]["chosen"] in {"approved", "requested"}
    assert decisions["view"]["authoritative"] is False


def test_memory_operations_report_exposes_view_contract(tmp_path: Path) -> None:
    report = memory_operations_report(tmp_path, run_id="missing")
    assert report["view"]["view_kind"] == "derived"
    assert report["view"]["source"] == "memory_operation_ledger"
    assert report["view"]["truncated"] is False


def _write_run(workspace: Path, events: list[dict[str, object]]) -> None:
    run_dir = workspace / ".krelcode" / "observability" / "runs" / "run-views"
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id="run-views", started_at=time.time(), workspace_root=str(workspace),
        code_version="test", provider="mock", model="mock", run_mode="test",
        permission_mode="default", config_hash="c", tool_catalog_hash="t",
        session_id="session-views",
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    envelopes = [
        EventEnvelope(
            run_id="run-views", sequence=int(item["sequence"]),
            timestamp=float(item["timestamp"]), source_timestamp=float(item["timestamp"]),
            observed_at=float(item["timestamp"]), event_id=str(item["event_id"]),
            trace_id=str(item["trace_id"]), session_id="session-views",
            turn_id="turn-1", kind=str(item["kind"]), name=str(item["name"]),
            payload=dict(item["payload"]), span_id=str(item["span_id"]),
            parent_span_id=str(item["parent_span_id"]),
        )
        for item in events
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item.to_dict()) for item in envelopes) + "\n",
        encoding="utf-8")


def test_failure_decision_tool_http_endpoints(tmp_path: Path) -> None:
    _write_run(tmp_path, _events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        for path, expected in (
            ("failure-context?before=2&after=1", "failure-context-v1"),
            ("decision-chain", "decision-chain-v1"),
            ("tool-chain", "tool-chain-v1"),
        ):
            with urllib.request.urlopen(
                f"{base}/api/v1/runs/run-views/{path}&token={TOKEN}"
                if "?" in path else
                f"{base}/api/v1/runs/run-views/{path}?token={TOKEN}",
                timeout=5,
            ) as response:
                body = json.loads(response.read().decode("utf-8"))
            assert response.status == 200
            assert body["view"]["schema_version"] == expected
        with urllib.request.urlopen(
            f"{base}/api/v1/runs/run-views/trace?token={TOKEN}", timeout=5
        ) as response:
            trace = json.loads(response.read().decode("utf-8"))
        assert trace["view"]["view_kind"] == "canonical"
    finally:
        instance.shutdown()
        thread.join(timeout=5)
