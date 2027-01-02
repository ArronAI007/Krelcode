"""View contracts, failure context, decision chain and tool chain projections."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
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
    build_narrative_report,
    build_tool_chain_report,
)
from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.core.messages import Message, ToolCall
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


def _write_run(
    workspace: Path,
    events: list[dict[str, object]],
    *,
    run_id: str = "run-views",
) -> None:
    run_dir = workspace / ".krelcode" / "observability" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id=run_id, started_at=time.time(), workspace_root=str(workspace),
        code_version="test", provider="mock", model="mock", run_mode="test",
        permission_mode="default", config_hash="c", tool_catalog_hash="t",
        session_id="session-views",
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    envelopes = [
        EventEnvelope(
            run_id=run_id, sequence=int(item["sequence"]),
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
            ("narrative?after_sequence=0&limit=3", "narrative-v1"),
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


def test_narrative_report_is_incremental_and_viewed_as_lossy() -> None:
    events = _events()
    first = build_narrative_report(events, run_id="run-views", after_sequence=0, limit=4)
    assert first["count"] == 4
    assert first["incremental"]["has_more"] is True
    assert first["incremental"]["cursor"] == 4
    assert first["view"]["lossy"] is True
    assert first["view"]["truncated"] is True
    second = build_narrative_report(
        events, run_id="run-views",
        after_sequence=int(first["incremental"]["next_after_sequence"]), limit=10)
    assert all(node["sequence"] > 4 for node in second["nodes"])
    assert second["incremental"]["has_more"] is False
    assert second["incremental"]["cursor"] == 8
    kinds = {node["name"]: node["kind"] for node in first["nodes"] + second["nodes"]}
    assert kinds["model_route_selected"] == "event"
    assert kinds["tool_call_completed"] == "tool"
    assert kinds["approval_requested"] == "decision"


def test_content_blob_store_redacts_dedupes_and_prunes(tmp_path: Path) -> None:
    from krelcode.core.fsutils import ContentBlobStore

    store = ContentBlobStore(tmp_path / "blobs", redactor=lambda text: text.replace("secret", "***"))
    ref1 = store.put_text("hello secret")
    ref2 = store.put_text("hello secret")
    assert ref1 == ref2
    assert ref1.startswith("blob:sha256:")
    assert store.get_text(ref1) == "hello ***"
    ref3 = store.put_json({"b": 2, "a": 1})
    assert store.get_json(ref3) == {"a": 1, "b": 2}
    assert store.stats()["count"] == 2
    result = store.prune([ref1], dry_run=True)
    assert len(result["removed"]) == 1
    assert store.stats()["count"] == 2
    result = store.prune([ref1])
    assert result["removed"] == [ref3.split(":")[-1]]
    assert store.stats()["count"] == 1
    try:
        store.parse_ref("blob:sha256:../../etc/passwd")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid ref accepted")


def test_time_travel_large_tool_content_uses_blob_ref(tmp_path: Path) -> None:
    from krelcode.state.session.session_files import TimeTravelRecorder, load_time_travel_records
    from krelcode.core.events import EventBus, ToolCallCompleted

    big = "line\n" * 2_000
    history: list[Message] = [Message.system("system")]
    bus = EventBus()
    recorder = TimeTravelRecorder(tmp_path, lambda: history, session_id="session-blob")
    recorder.attach(bus)
    call = ToolCall(id="big-1", name="run_command", arguments={"command": "cat big"})
    import asyncio
    asyncio.run(bus.emit(ToolCallCompleted(call, big, False, observed_at=20.0)))
    recorder.detach()
    records, meta = load_time_travel_records(tmp_path, session_id="session-blob")
    assert meta["source"] == "time_travel_recorder"
    tool_record = next(item for item in records if item.get("type") == "tool_result")
    assert tool_record.get("content_blob") is True
    ref = str(tool_record.get("content_ref") or "")
    assert ref.startswith("blob:sha256:")
    from krelcode.core.fsutils import ContentBlobStore
    from krelcode.core.layout import WorkspaceLayout

    blobs = ContentBlobStore(WorkspaceLayout.for_workspace(tmp_path).time_travel / "blobs")
    assert blobs.get_text(ref) == big
    assert len(str(tool_record.get("content") or "")) <= 500


def test_trace_block_and_traced_helpers_are_opt_in_bounded() -> None:
    import asyncio

    from krelcode.core.trace_spans import (
        trace_active,
        trace_block,
        trace_capture,
        trace_last_error,
        traced,
    )

    seen: list[dict[str, object]] = []
    assert trace_active() is False
    with trace_block("inactive"):
        pass
    assert seen == []

    with trace_capture(seen.append):
        assert trace_active() is True
        with trace_block("block", payload={"api_key": "secret", "items": list(range(100))},
                         redact=lambda text: text.replace("secret", "***")):
            pass

        @traced(capture_args=True, capture_return=True)
        def add(a: int, b: int) -> int:
            return a + b

        @traced(capture_return=True)
        async def async_add(a: int, b: int) -> int:
            return a + b

        assert add(1, 2) == 3

        async def run_async() -> int:
            return await async_add(2, 3)

        assert asyncio.run(run_async()) == 5
        try:
            with trace_block("boom"):
                raise RuntimeError("bad")
        except RuntimeError:
            pass
    assert trace_active() is False
    assert len(seen) >= 8
    starts = [item for item in seen if item.get("type") == "span.start"]
    assert starts[0]["name"] == "block"
    payload = starts[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["api_key"] == "***REDACTED***"
    assert len(payload["items"]) == 50
    ends = [item for item in seen if item.get("type") == "span.end"]
    assert any(item.get("status") == "error" for item in ends)
    values = [item for item in seen if item.get("type") == "span.value"]
    assert len(values) == 2
    # A broken sink records visibility but never breaks the wrapped function.
    def bad_sink(_: object) -> None:
        raise RuntimeError("sink down")
    with trace_capture(bad_sink):
        with trace_block("safe"):
            pass
    assert "sink down" in trace_last_error()


def test_explicit_decision_event_is_contractual_and_projectable(tmp_path: Path) -> None:
    from krelcode.core.context_events import DecisionRecorded
    from krelcode.core.session_events import SessionEventKind, session_event_kind
    from krelcode.core.redact import SecretRedactor
    from krelcode.observability.projection import EventProjector
    from krelcode.state.session.session_files import (
        TimeTravelRecorder,
        load_time_travel_records,
    )
    from krelcode.core.events import EventBus

    event = DecisionRecorded(
        decision_id="d-1", kind="model_route", candidates=("fast", "deep"),
        chosen="deep", reason="multi-step", policy="route-policy",
        evidence_digest="e" * 32, actor="router", session_id="session-decision",
    )
    assert session_event_kind(event) is SessionEventKind.DECISION
    projector = EventProjector("run-views", SecretRedactor())
    projector.session_id = "session-decision"
    projector.turn_id = "turn-1"
    envelope = projector.project(event, sequence=1)
    assert envelope.kind == "decision"
    assert envelope.name == "decision_recorded"
    assert envelope.payload["kind"] == "model_route"
    assert envelope.payload["chosen"] == "deep"
    assert envelope.payload["candidates"] == ["fast", "deep"]

    history: list[Message] = []
    bus = EventBus()
    recorder = TimeTravelRecorder(tmp_path, lambda: history, session_id="session-decision")
    recorder.attach(bus)
    import asyncio

    asyncio.run(bus.emit(event))
    recorder.detach()
    records, meta = load_time_travel_records(tmp_path, session_id="session-decision")
    assert meta["source"] == "time_travel_recorder"
    decision_records = [item for item in records if item.get("type") == "decision"]
    assert len(decision_records) == 1
    assert decision_records[0]["decision_kind"] == "model_route"
    assert decision_records[0]["chosen"] == "deep"

    decision_view = build_decision_chain_report([
        _ev(1, "decision_recorded", "decision", payload={
            "decision_id": "d-1", "decision_kind": "model_route",
            "candidates": ["fast", "deep"], "chosen": "deep",
            "reason": "multi-step", "policy": "route-policy",
        })
    ], run_id="run-views")
    assert decision_view["count"] == 1
    assert decision_view["decisions"][0]["chosen"] == "deep"


def test_derived_summary_service_cache_budget_and_http(tmp_path: Path) -> None:
    from krelcode.interfaces.webui.service import (
        DerivedSummaryService,
        SummaryError,
    )

    events = _events()
    calls = {"count": 0}

    class Provider:
        name = "fake-provider"
        def summarize(self, context: object) -> str:
            calls["count"] += 1
            return "derived summary text " + "x" * 200

    service = DerivedSummaryService(
        tmp_path, provider=Provider(), max_chars=200,
        max_calls_per_run=1, cache_ttl_seconds=3600)
    first = service.summarize_run("run-views", events)
    assert first["cached"] is False
    assert first["provider"] == "fake-provider"
    assert first["provenance"]["authoritative"] is False
    assert first["provenance"]["synthesized"] is True
    assert first["view"]["view_kind"] == "derived"
    assert first["view"]["lossy"] is True
    assert len(str(first["summary"])) <= 200
    assert first["budget"]["used"] == 1
    assert calls["count"] == 1
    cache_files = list((tmp_path / ".krelcode" / "observability" / "summaries").glob("*/*.json"))
    assert cache_files
    second = service.summarize_run("run-views", events)
    assert second["cached"] is True
    assert calls["count"] == 1
    try:
        service.summarize_run("run-views", events, force=True)
    except SummaryError as exc:
        assert exc.code == "summary_budget_exhausted"
    else:
        raise AssertionError("budget not enforced")
    disabled = DerivedSummaryService(tmp_path, enabled=False)
    try:
        disabled.summarize_run("run-views", events)
    except SummaryError as exc:
        assert exc.code == "summary_disabled"
    else:
        raise AssertionError("disabled service accepted request")
    class Broken:
        name = "broken"
        def summarize(self, context: object) -> str:
            raise RuntimeError("provider down")
    broken = DerivedSummaryService(tmp_path, provider=Broken(), max_calls_per_run=2)
    try:
        broken.summarize_run("run-broken", events)
    except SummaryError as exc:
        assert exc.code == "summary_provider_error"
        assert "provider down" in str(exc)
    else:
        raise AssertionError("provider error swallowed")

    http_service = DerivedSummaryService(
        tmp_path, provider=Provider(), max_chars=120,
        max_calls_per_run=2, cache_ttl_seconds=3600)
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(
        ("127.0.0.1", 0), store, TOKEN, summary_service=http_service)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/summary?token={TOKEN}",
            data=json.dumps({"force": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["schema"] == "derived-summary-v1"
        assert body["provenance"]["authoritative"] is False
        assert body["view"]["lossy"] is True
    finally:
        instance.shutdown()
        thread.join(timeout=5)
    # Disabled server returns visible 403, never silently generates.
    no_summary = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=no_summary.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{no_summary.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/summary?token={TOKEN}",
            data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 403
        else:
            raise AssertionError("disabled summary endpoint returned 200")
    finally:
        no_summary.shutdown()
        thread.join(timeout=5)


def test_diagnosis_report_constraints_collaboration_and_regression(tmp_path: Path) -> None:
    from krelcode.interfaces.webui import DiagnosisService, build_diagnosis_report

    events: list[dict[str, object]] = []
    seq = 1
    for index in range(3):
        events.append(_ev(seq, "tool_call_started", "tool", span_id="tool-loop",
                          payload={"tool_call": {
                              "id": f"call-{index}", "name": "read_file",
                              "arguments": {"path": "same.py"}}}))
        events.append(_ev(seq + 1, "tool_call_completed", "tool", span_id="tool-loop",
                          payload={
                              "tool_call": {"id": f"call-{index}", "name": "read_file"},
                              "is_error": False, "content_chars": 10,
                              "execution": {"status": "success",
                                            "side_effect_observed": False}}))
        seq += 2
    events.append(_ev(seq, "tool_call_completed", "tool", span_id="tool-risk",
                      payload={
                          "tool_call": {"id": "call-risk", "name": "write_file"},
                          "is_error": True, "content_chars": 10,
                          "execution": {"status": "failed",
                                        "side_effect_observed": True,
                                        "side_effect_status": "unknown"},
                          "diagnostics": {"error_kind": "runtime_exception"}}))
    seq += 1
    events.append(_ev(seq, "subagent_spawned", "subagent", span_id="sub",
                      payload={"required_facts": ["budget", "risk"],
                               "facts": ["budget"]}))
    seq += 1
    events.append(_ev(seq, "acceptance_evaluated", "run", span_id="verify",
                      payload={"acceptance": {"passed": False, "status": "failed",
                                              "reason": "tests failed"}}))
    seq += 1
    events.append(_ev(seq, "run_finished", "run", span_id="run"))
    report = build_diagnosis_report(
        events, run_id="run-views",
        contract={"enforce_acceptance": True})
    assert report["schema"] == "diagnosis-v1"
    assert report["view"]["view_kind"] == "derived"
    assert report["view"]["authoritative"] is False
    modes = {item["mode"] for item in report["collaboration_findings"]}
    assert "repeated_tool_loop" in modes
    assert "handoff_information_loss" in modes
    assert "premature_termination" in modes
    constraint_ids = {item["constraint_id"]: item["verdict"]
                      for item in report["constraint_checks"]}
    assert constraint_ids["side_effect.safety"] == "unknown"
    assert constraint_ids["acceptance.contract"] == "violated"
    assert constraint_ids["plan.progress"] == "violated"
    critical = report["critical"]
    assert critical is not None
    assert critical["sequence"] == 2
    assert critical["method"] in {"deterministic", "constraint_validation"}
    suggestions = {item["failure_class"] for item in report["recovery_suggestions"]}
    assert "repeated_exploration" in suggestions
    assert "side_effect_unknown" in suggestions
    rerun = report["rerun_plan"]
    assert rerun["default_mode"] == "plan_only"
    assert rerun["approval_required"] is True
    assert rerun["requires_isolated_workspace"] is True
    assert rerun["side_effect_review_required"] is True

    service = DiagnosisService(tmp_path)
    exported = service.export_regression(
        "run-views", events, contract={"enforce_acceptance": True})
    path = Path(exported["path"])
    assert path.is_file()
    assert path.parent == tmp_path / ".krelcode" / "observability" / "regression-cases"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["schema"] == "regression-case-v1"
    assert record["diagnosis"]["critical"]["sequence"] == 2
    assert record["view"]["lossy"] is True


def test_failure_diagnosis_http_get_and_regression_export(tmp_path: Path) -> None:
    _write_run(tmp_path, _events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        with urllib.request.urlopen(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            timeout=5,
        ) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["schema"] == "diagnosis-v1"
        assert body["critical"] is not None
        assert body["constraint_checks"]
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            data=b"{}", headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            exported = json.loads(response.read().decode("utf-8"))
        assert exported["schema"] == "regression-case-v1"
        assert Path(exported["path"]).is_file()
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def _candidate_events() -> list[dict[str, object]]:
    return [
        _ev(1, "run_started", "run", span_id="run", payload={"task_id": "task-1"}),
        _ev(2, "tool_call_started", "tool", span_id="tool", parent_span_id="run",
            payload={"tool_call": {"id": "call-ok", "name": "read_file",
                                   "arguments": {"path": "a.py"}}}),
        _ev(3, "tool_call_completed", "tool", span_id="tool", parent_span_id="run",
            payload={"tool_call": {"id": "call-ok", "name": "read_file"},
                     "is_error": False, "content_chars": 10,
                     "execution": {"status": "success",
                                   "side_effect_observed": False}}),
        _ev(4, "acceptance_evaluated", "run", span_id="verify",
            payload={"acceptance": {"passed": True, "status": "passed"}}),
        _ev(5, "run_finished", "run", span_id="run"),
    ]


def test_repair_plan_validation_states_and_persistence(tmp_path: Path) -> None:
    from krelcode.interfaces.webui import DiagnosisService

    baseline = _events()
    candidate = _candidate_events()
    service = DiagnosisService(tmp_path)
    plan = service.plan_repair("run-views", baseline, edit="retry without command")
    assert plan["schema"] == "repair-plan-v1"
    assert plan["default_mode"] == "plan_only"
    assert plan["approval_required"] is True
    assert plan["requires_isolated_workspace"] is True
    assert Path(str(plan["artifact_path"])).is_file()

    not_run = service.validate_repair("run-views", baseline)
    assert not_run["validation_status"] == "not_run"
    assert not_run["fix_validated"] is None
    assert not_run["after"] is None

    verified = service.validate_repair(
        "run-views", baseline, candidate_events=candidate,
        candidate_run_id="run-fixed")
    assert verified["schema"] == "repair-validation-v1"
    assert verified["validation_status"] == "verified"
    assert verified["fix_validated"] is True
    assert verified["before"]["run_succeeded"] is False
    assert verified["after"]["run_succeeded"] is True
    assert verified["after"]["acceptance_passed"] is True
    assert verified["deltas"]["acceptance"] == "None -> True"
    assert Path(str(verified["artifact_path"])).is_file()
    assert verified["view"]["view_kind"] == "derived"

    failed = service.validate_repair("run-views", baseline, candidate_events=baseline)
    assert failed["validation_status"] == "failed"
    assert failed["fix_validated"] is False

    awaiting = service.validate_repair(
        "run-views", baseline, executor=lambda _plan: {}, approval=False)
    assert awaiting["validation_status"] == "awaiting_approval"
    assert awaiting["fix_validated"] is None

    executed = service.validate_repair(
        "run-views", baseline,
        executor=lambda _plan: {"candidate_events": candidate,
                                "candidate_run_id": "run-exec"},
        approval=True)
    assert executed["validation_status"] == "verified"
    assert executed["candidate_source"] == "executor"

    broken = service.validate_repair(
        "run-views", baseline,
        executor=lambda _plan: (_ for _ in ()).throw(RuntimeError("executor down")),
        approval=True)
    assert broken["validation_status"] == "failed"
    assert broken["fix_validated"] is False
    assert any("executor down" in item for item in broken["errors"])


def test_repair_plan_and_validate_http_actions(tmp_path: Path) -> None:
    _write_run(tmp_path, _events())
    _write_run(tmp_path, _candidate_events(), run_id="run-fixed")
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        def post(body: dict[str, object]) -> dict[str, object]:
            request = urllib.request.Request(
                f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.loads(response.read().decode("utf-8"))

        plan = post({"action": "plan_repair", "edit": "use fixed tool"})
        assert plan["schema"] == "repair-plan-v1"
        validation = post({
            "action": "validate_repair",
            "candidate_run_id": "run-fixed",
        })
        assert validation["schema"] == "repair-validation-v1"
        assert validation["validation_status"] == "verified"
        assert validation["fix_validated"] is True
        assert validation["candidate_run_id"] == "run-fixed"
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def test_three_layer_root_cause_analysis_span_trace_session(tmp_path: Path) -> None:
    from krelcode.interfaces.webui import DiagnosisService, build_diagnosis_report
    from krelcode.observability.health_stats import build_span_health_report
    from krelcode.observability.semantic_trace import build_semantic_trace

    # Layer 1: span-level health report.
    span_report = build_span_health_report(build_semantic_trace([]))
    assert span_report["analysis_level"] == "span"
    assert span_report["view"]["schema_version"] == "span-health-v1"

    # Layer 2: trace/run-level diagnosis.
    trace_report = build_diagnosis_report(_events(), run_id="run-views")
    assert trace_report["analysis_level"] == "trace"
    assert trace_report["critical"] is not None
    assert trace_report["constraint_checks"]

    # Layer 3: session-level diagnosis across multiple runs in one session.
    _write_run(tmp_path, _events())
    _write_run(tmp_path, _candidate_events(), run_id="run-fixed")
    service = DiagnosisService(tmp_path)
    session = service.diagnose_session("session-views")
    assert session["schema"] == "session-diagnosis-v1"
    assert session["analysis_level"] == "session"
    assert session["run_count"] == 2
    assert session["failed_run_count"] == 1
    assert session["succeeded_run_count"] == 1
    assert session["session_critical"]["run_id"] == "run-views"
    assert session["session_critical"]["scope"] == "session"
    assert session["view"]["schema_version"] == "session-diagnosis-v1"
    patterns = {item["mode"]: item for item in session["recurring_patterns"]}
    assert "side_effect.safety" in patterns
    assert len(session["runs"]) == 2
    assert any(run["run_id"] == "run-fixed" and run["metrics"]["run_succeeded"] for run in session["runs"])


def test_session_diagnosis_http_scope(tmp_path: Path) -> None:
    _write_run(tmp_path, _events())
    _write_run(tmp_path, _candidate_events(), run_id="run-fixed")
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        with urllib.request.urlopen(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?scope=session&token={TOKEN}",
            timeout=5,
        ) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["schema"] == "session-diagnosis-v1"
        assert body["analysis_level"] == "session"
        assert body["run_count"] == 2
        assert set(body["checks"]) == {
            "behavior_consistency", "context_forgetting",
            "goal_drift", "cumulative_errors"}
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def _span_analysis_events() -> list[dict[str, object]]:
    return [
        _ev(1, "llm_attempt_completed", "model", span_id="llm-1", payload={
            "model": "mock-model", "outcome": "completed",
            "temperature": 0.7, "top_p": 0.9, "max_tokens": 1000,
            "request_message_count": 3, "request_digest": "req-digest",
            "input_tokens": 100, "output_tokens": 20,
        }),
        _ev(2, "llm_response_received", "model", span_id="llm-1", payload={
            "model": "mock-model",
            "message": {"role": "assistant", "content": "final answer"},
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }),
        _ev(3, "tool_call_started", "tool", span_id="tool-1", payload={
            "tool_call": {"id": "call-1", "name": "read_file",
                          "arguments": {"path": "a.py"}},
            "tool_schema": {"required": ["path"],
                            "properties": {"path": {"type": "string"}}},
        }),
        _ev(4, "tool_call_completed", "tool", span_id="tool-1", payload={
            "tool_call": {"id": "call-1", "name": "read_file"},
            "is_error": False, "content_chars": 12,
            "execution": {"status": "success"},
        }),
        _ev(5, "knowledge_loaded", "retrieval", span_id="ret-1", payload={
            "query_chars": 25, "query_digest": "q-digest",
            "query_vector_norm": 1.0, "vector_quality": 0.9,
            "document_ids": ["doc-1"], "chunk_ids": ["chunk-1"],
            "relevance_scores": [0.9], "required_aspects": ["a", "b"],
            "covered_aspects": ["a", "b"],
        }),
    ]


def test_span_analysis_llm_tool_retrieval_checks() -> None:
    from krelcode.interfaces.webui.service import build_span_analysis_report

    report = build_span_analysis_report(
        _span_analysis_events(), run_id="run-views")
    assert report["schema"] == "span-analysis-v1"
    assert report["analysis_level"] == "span"
    assert report["view"]["view_kind"] == "derived"
    assert report["summary"]["LLM"]["pass"] == 1
    assert report["summary"]["TOOL"]["pass"] == 1
    assert report["summary"]["RETRIEVAL"]["pass"] == 1
    by_kind = {item["kind"]: item for item in report["spans"]}
    assert set(by_kind["LLM"]["checks"]) == {
        "prompt_context", "model_parameters", "output_consistency"}
    assert set(by_kind["TOOL"]["checks"]) == {
        "tool_name", "arguments_validation", "result_validation"}
    assert set(by_kind["RETRIEVAL"]["checks"]) == {
        "query_quality", "relevance", "aspect_coverage"}
    assert by_kind["LLM"]["checks"]["model_parameters"]["verdict"] == "pass"
    assert by_kind["LLM"]["checks"]["output_consistency"]["verdict"] == "pass"
    assert by_kind["TOOL"]["checks"]["arguments_validation"]["verdict"] == "pass"
    assert by_kind["RETRIEVAL"]["checks"]["relevance"]["verdict"] == "pass"
    assert by_kind["RETRIEVAL"]["checks"]["aspect_coverage"]["verdict"] == "pass"


def test_span_analysis_reports_failures_and_missing_metadata() -> None:
    from krelcode.interfaces.webui.service import build_span_analysis_report

    bad_events = [
        _ev(1, "llm_attempt_completed", "model", span_id="llm-bad", payload={
            "model": "m", "outcome": "completed",
            "temperature": 5.0, "top_p": 2.0, "max_tokens": 0,
            "request_message_count": 0,
        }),
        _ev(2, "llm_response_received", "model", span_id="llm-bad", payload={
            "model": "m", "message": {"role": "assistant", "content": ""},
        }),
        _ev(3, "tool_call_started", "tool", span_id="tool-bad", payload={
            "tool_call": {"id": "bad-1", "name": "read_file",
                          "arguments": {"path": 123}},
            "tool_schema": {"required": ["path"],
                            "properties": {"path": {"type": "string"}}},
        }),
        _ev(4, "tool_call_completed", "tool", span_id="tool-bad", payload={
            "tool_call": {"id": "bad-1", "name": "read_file"},
            "is_error": False, "execution": {"status": "success"},
        }),
        _ev(5, "knowledge_loaded", "retrieval", span_id="ret-bad", payload={
            "query_chars": 0, "query_vector_norm": 0.0,
            "document_ids": [], "required_aspects": ["a"],
            "covered_aspects": [],
        }),
    ]
    report = build_span_analysis_report(bad_events, run_id="run-views")
    by_kind = {item["kind"]: item for item in report["spans"]}
    llm = by_kind["LLM"]["checks"]
    assert llm["prompt_context"]["verdict"] == "fail"
    assert llm["model_parameters"]["verdict"] == "fail"
    assert "temperature_out_of_range" in llm["model_parameters"]["detail"]
    assert llm["output_consistency"]["verdict"] == "fail"
    tool = by_kind["TOOL"]["checks"]
    assert tool["arguments_validation"]["verdict"] == "fail"
    assert "type:path" in tool["arguments_validation"]["detail"]
    retrieval = by_kind["RETRIEVAL"]["checks"]
    assert retrieval["query_quality"]["verdict"] == "fail"
    assert retrieval["relevance"]["verdict"] == "fail"
    assert retrieval["aspect_coverage"]["verdict"] == "fail"

    missing = build_span_analysis_report([
        _ev(1, "llm_attempt_completed", "model", span_id="llm-min", payload={}),
        _ev(2, "knowledge_loaded", "retrieval", span_id="ret-min", payload={}),
    ], run_id="run-views")
    missing_by_kind = {item["kind"]: item for item in missing["spans"]}
    assert missing_by_kind["LLM"]["checks"]["model_parameters"]["verdict"] == "unknown"
    assert missing_by_kind["LLM"]["checks"]["prompt_context"]["coverage"] == "missing"
    assert missing_by_kind["RETRIEVAL"]["checks"]["relevance"]["verdict"] == "unknown"
    assert missing_by_kind["RETRIEVAL"]["checks"]["aspect_coverage"]["coverage"] == "missing"


def test_span_analysis_http_endpoint(tmp_path: Path) -> None:
    from krelcode.interfaces.webui.service import SpanAnalysisService

    _write_run(tmp_path, _span_analysis_events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(
        ("127.0.0.1", 0), store, TOKEN,
        span_analysis_service=SpanAnalysisService(tmp_path))
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        with urllib.request.urlopen(
            f"{base}/api/v1/runs/run-views/span-analysis?token={TOKEN}",
            timeout=5,
        ) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["schema"] == "span-analysis-v1"
        assert body["analysis_level"] == "span"
        assert body["summary"]["LLM"]["total"] == 1
        assert body["summary"]["TOOL"]["total"] == 1
        assert body["summary"]["RETRIEVAL"]["total"] == 1
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def _trace_events() -> list[dict[str, object]]:
    return [
        _ev(1, "run_started", "run", span_id="run"),
        _ev(2, "step_started", "step", payload={"step": 1}),
        _ev(3, "llm_attempt_completed", "model", span_id="llm1",
            payload={"call_id": "c1", "attempt_index": 0}),
        _ev(4, "llm_response_received", "model", span_id="llm1", payload={
            "message": {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "tool-1", "name": "read_file",
                                        "arguments": {}}]}}),
        _ev(5, "tool_call_started", "tool", span_id="tool1", payload={
            "tool_call": {"id": "tool-1", "name": "read_file",
                          "arguments": {"path": "a"}}}),
        _ev(6, "tool_call_completed", "tool", span_id="tool1", payload={
            "tool_call": {"id": "tool-1", "name": "read_file"},
            "is_error": False}),
        _ev(7, "step_started", "step", payload={"step": 2}),
        _ev(8, "llm_response_received", "model", span_id="llm2", payload={
            "message": {"role": "assistant", "content": "done"}}),
        _ev(9, "run_finished", "run", span_id="run"),
    ]


def test_trace_analysis_path_loop_backtracking_and_data_passing() -> None:
    from krelcode.interfaces.webui.service import build_trace_analysis_report

    good = build_trace_analysis_report(
        _trace_events(), run_id="run-views",
        expected_path=["run_started", "model", "tool", "model", "finish"])
    assert good["schema"] == "trace-analysis-v1"
    assert good["analysis_level"] == "trace"
    assert good["checks"]["path_conformance"]["verdict"] == "pass"
    assert good["checks"]["step_monotonicity"]["verdict"] == "pass"
    assert good["checks"]["retry_bounds"]["verdict"] == "pass"
    assert good["checks"]["loop_detection"]["verdict"] == "pass"
    assert good["checks"]["backtracking"]["verdict"] == "pass"
    assert good["checks"]["data_passing"]["verdict"] == "pass"
    assert good["verdict"] == "pass"

    bad_events = [
        _ev(1, "run_started", "run", span_id="run"),
        _ev(2, "step_started", "step", payload={"step": 3}),
        _ev(3, "step_started", "step", payload={"step": 1}),
        _ev(4, "llm_attempt_completed", "model", span_id="llm1",
            payload={"call_id": "c1", "attempt_index": 11}),
        _ev(5, "llm_response_received", "model", span_id="llm1", payload={
            "message": {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "c1", "name": "read_file",
                                        "arguments": {}}]}}),
        _ev(6, "tool_call_started", "tool", span_id="tool1", payload={
            "tool_call": {"id": "c1", "name": "write_file",
                          "arguments": {"path": "x"}}}),
        _ev(7, "tool_call_started", "tool", span_id="tool2", payload={
            "tool_call": {"id": "c9", "name": "read_file",
                          "arguments": {"path": "x"}}}),
        _ev(8, "tool_call_started", "tool", span_id="tool2", payload={
            "tool_call": {"id": "c9", "name": "read_file",
                          "arguments": {"path": "x"}}}),
        _ev(9, "tool_call_started", "tool", span_id="tool2", payload={
            "tool_call": {"id": "c9", "name": "read_file",
                          "arguments": {"path": "x"}}}),
        _ev(10, "tool_call_completed", "tool", span_id="tool1", payload={
            "tool_call": {"id": "c1", "name": "write_file"},
            "is_error": False}),
        _ev(11, "subagent_spawned", "subagent", span_id="sub",
            payload={"required_facts": ["a", "b"], "facts": ["a"]}),
        _ev(12, "run_finished", "run", span_id="run"),
    ]
    bad = build_trace_analysis_report(
        bad_events, run_id="run-views",
        expected_path=["run_started", "model", "retrieval", "finish"])
    checks = bad["checks"]
    assert checks["path_conformance"]["verdict"] == "fail"
    assert "missing:retrieval" in checks["path_conformance"]["detail"]
    assert checks["step_monotonicity"]["verdict"] == "warn"
    assert checks["retry_bounds"]["verdict"] == "fail"
    assert checks["loop_detection"]["verdict"] == "fail"
    assert checks["loop_detection"]["max_repeat"] == 3
    assert checks["data_passing"]["verdict"] == "fail"
    detail = checks["data_passing"]["detail"]
    assert "name_mismatch:c1" in detail
    assert "handoff_missing:a,b" in detail or "handoff_missing:b" in detail
    assert bad["view"]["view_kind"] == "derived"

    minimal = build_trace_analysis_report([
        _ev(1, "run_started", "run", span_id="run"),
        _ev(2, "run_finished", "run", span_id="run"),
    ], run_id="run-views")
    assert minimal["checks"]["retry_bounds"]["verdict"] == "unknown"
    assert minimal["checks"]["loop_detection"]["verdict"] == "unknown"
    assert minimal["checks"]["data_passing"]["verdict"] == "unknown"


def test_trace_analysis_http_endpoint(tmp_path: Path) -> None:
    from krelcode.interfaces.webui.service import SpanAnalysisService

    _write_run(tmp_path, _trace_events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(
        ("127.0.0.1", 0), store, TOKEN,
        span_analysis_service=SpanAnalysisService(tmp_path))
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        with urllib.request.urlopen(
            f"{base}/api/v1/runs/run-views/trace-analysis?expected_path=run_started,model,tool,model,finish&token={TOKEN}",
            timeout=5,
        ) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["schema"] == "trace-analysis-v1"
        assert body["analysis_level"] == "trace"
        assert body["expected_path"] == ["run_started", "model", "tool", "model", "finish"]
        assert body["checks"]["path_conformance"]["verdict"] == "pass"
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def _session_run_events(
    *, goal: str, model: str, tool: str, task_type: str,
    with_context: bool, finish: str, acceptance: bool | None = None,
) -> list[dict[str, object]]:
    events: list[dict[str, object]] = [
        _ev(1, "run_started", "run", span_id="run",
            payload={"input": goal, "workflow": {"task_type": task_type}}),
        _ev(2, "llm_attempt_completed", "model", span_id="llm",
            payload={"call_id": "c1", "provider": "p", "model": model,
                     "outcome": "completed"}),
        _ev(3, "tool_call_started", "tool", span_id="tool",
            payload={"tool_call": {"id": "call-1", "name": tool,
                                   "arguments": {"path": "a.py"}}}),
        _ev(4, "tool_call_completed", "tool", span_id="tool",
            payload={"tool_call": {"id": "call-1", "name": tool},
                     "is_error": False, "execution": {"status": "success"}}),
    ]
    seq = 5
    if with_context:
        events.append(_ev(seq, "memory_loaded", "memory", span_id="mem",
                          payload={"entry_ids": ["m1"], "status": "ok"}))
        seq += 1
        events.append(_ev(seq, "context_manifest_created", "context",
                          span_id="ctx", payload={"manifest": {"tokens": 10}}))
        seq += 1
    if acceptance is not None:
        events.append(_ev(seq, "acceptance_evaluated", "run", span_id="verify",
                          payload={"acceptance": {"passed": acceptance,
                                                  "status": "passed" if acceptance else "failed"}}))
        seq += 1
    events.append(_ev(seq, finish, "run", span_id="run"))
    return events


def test_session_evolution_checks_behavior_context_goals_errors(tmp_path: Path) -> None:
    from krelcode.interfaces.webui import DiagnosisService

    _write_run(tmp_path, _session_run_events(
        goal="fix login bug", model="m1", tool="read_file", task_type="bug_fix",
        with_context=True, finish="run_finished", acceptance=True), run_id="run-a")
    _write_run(tmp_path, _session_run_events(
        goal="fix login bug", model="m1", tool="read_file", task_type="bug_fix",
        with_context=False, finish="run_finished", acceptance=True), run_id="run-b")
    _write_run(tmp_path, _session_run_events(
        goal="write a completely unrelated cooking recipe", model="m2",
        tool="write_file", task_type="cooking", with_context=False,
        finish="run_failed", acceptance=False), run_id="run-c")
    service = DiagnosisService(tmp_path)
    session = service.diagnose_session("session-views")
    checks = session["checks"]
    assert set(checks) == {
        "behavior_consistency", "context_forgetting",
        "goal_drift", "cumulative_errors"}
    assert checks["behavior_consistency"]["verdict"] == "warn"
    assert "model_route_changed" in checks["behavior_consistency"]["detail"]
    assert checks["context_forgetting"]["verdict"] == "fail"
    assert "repeated_goal_without_context" in checks["context_forgetting"]["detail"]
    assert checks["goal_drift"]["verdict"] == "fail"
    assert checks["cumulative_errors"]["verdict"] in {"warn", "fail"}
    assert checks["cumulative_errors"]["failed_runs"] == 1
    assert session["verdict"] == "fail"
    assert session["coverage"] in {"partial", "full"}

    # Consistent session passes all evolution checks.
    good_dir = tmp_path / "good"
    _write_run(good_dir, _session_run_events(
        goal="fix login bug", model="m1", tool="read_file", task_type="bug_fix",
        with_context=True, finish="run_finished", acceptance=True), run_id="run-1")
    _write_run(good_dir, _session_run_events(
        goal="fix login bug", model="m1", tool="read_file", task_type="bug_fix",
        with_context=True, finish="run_finished", acceptance=True), run_id="run-2")
    good = DiagnosisService(good_dir).diagnose_session("session-views")
    assert good["verdict"] == "pass"
    assert all(item["verdict"] == "pass" for item in good["checks"].values())


def test_diagnosis_judge_evidence_grounding_cache_budget(tmp_path: Path) -> None:
    from krelcode.interfaces.webui import build_diagnosis_report
    from krelcode.state.session.judge import (
        DiagnosisJudgeService,
        JudgeError,
    )

    calls = {"n": 0}

    class Provider:
        name = "fake-judge"
        def judge(self, packet):
            calls["n"] += 1
            assert "diagnosis" in packet and "event_samples" in packet
            return {
                "findings": [
                    {"mode": "reasoning_action_mismatch", "sequence": 7,
                     "confidence": 0.8, "evidence_refs": ["seq:7"],
                     "rationale": "intent/action mismatch"},
                    {"mode": "not_allowed", "sequence": 7,
                     "confidence": 0.9, "evidence_refs": ["seq:7"],
                     "rationale": "bad mode"},
                    {"mode": "goal_drift", "sequence": 7,
                     "confidence": 0.5, "evidence_refs": ["seq:999"],
                     "rationale": "hallucinated evidence"},
                ],
                "ranked_root_causes": [
                    {"mode": "root_cause", "sequence": 7,
                     "evidence_refs": ["seq:7"], "reason": "primary cause"},
                ],
            }

    events = _events()
    diagnosis = build_diagnosis_report(events, run_id="run-views")
    service = DiagnosisJudgeService(
        tmp_path, enabled=True, provider=Provider(), max_calls_per_run=1,
        cache_ttl_seconds=3600)
    result = service.judge_run("run-views", events, diagnosis=diagnosis)
    assert result["schema"] == "diagnosis-judge-v1"
    assert result["provenance"]["authoritative"] is False
    assert result["provenance"]["derived"] is True
    assert result["view"]["view_kind"] == "derived"
    assert result["view"]["authoritative"] is False
    assert result["cached"] is False
    assert len(result["findings"]) == 1
    finding = result["findings"][0]
    assert finding["mode"] == "reasoning_action_mismatch"
    assert finding["evidence_refs"] == ["seq:7"]
    assert finding["authoritative"] is False
    reasons = {item["reason"] for item in result["rejected_findings"]}
    assert "mode_not_allowed" in reasons
    assert "missing_or_unknown_evidence_ref" in reasons
    assert result["ranked_root_causes"][0]["mode"] == "root_cause"
    assert calls["n"] == 1
    cached = service.judge_run("run-views", events, diagnosis=diagnosis)
    assert cached["cached"] is True
    assert calls["n"] == 1
    try:
        service.judge_run("run-views", events, diagnosis=diagnosis, force=True)
    except JudgeError as exc:
        assert exc.code == "judge_budget_exhausted"
    else:
        raise AssertionError("judge budget not enforced")
    disabled = DiagnosisJudgeService(tmp_path, enabled=False)
    try:
        disabled.judge_run("run-views", events)
    except JudgeError as exc:
        assert exc.code == "judge_disabled"
    else:
        raise AssertionError("disabled judge ran")
    class Broken:
        name = "broken"
        def judge(self, packet):
            raise RuntimeError("judge down")
    broken = DiagnosisJudgeService(tmp_path, enabled=True, provider=Broken(), max_calls_per_run=2)
    try:
        broken.judge_run("run-other", events)
    except JudgeError as exc:
        assert exc.code == "judge_provider_error"
        assert "judge down" in str(exc)
    else:
        raise AssertionError("provider error swallowed")
    # Default deterministic rubric provider remains offline and grounded.
    rubric = DiagnosisJudgeService(tmp_path, enabled=True)
    default_result = rubric.judge_run("run-views", events, diagnosis=diagnosis)
    assert default_result["provider"] == "rubric-v1"
    assert all(item["evidence_refs"] for item in default_result["findings"])
    assert "proposed_constraints" in default_result
    assert "rejected_constraints" in default_result
    proposed = {item["constraint_id"]: item for item in default_result["proposed_constraints"]}
    assert proposed["judge.no-terminal-failure"]["verdict"] == "violated"


def test_failure_diagnosis_judge_http_action(tmp_path: Path) -> None:
    from krelcode.state.session.judge import DiagnosisJudgeService
    _write_run(tmp_path, _events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN, judge_service=DiagnosisJudgeService(tmp_path, enabled=True))
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            data=json.dumps({"action": "judge", "force": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["schema"] == "diagnosis-judge-v1"
        assert body["provenance"]["authoritative"] is False
        assert body["view"]["lossy"] is True
        assert "findings" in body and "rejected_findings" in body
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def test_judge_calibration_metrics() -> None:
    from krelcode.state.session.task_recovery import evaluate_judge_predictions

    cases = [
        {"case_id": "c1", "expected_mode": "reasoning_action_mismatch",
         "expected_sequence": 7},
        {"case_id": "c2", "expected_mode": "goal_drift",
         "expected_sequence": 2},
        {"case_id": "c3", "expected_mode": "prompt_context",
         "expected_sequence": 1},
    ]
    predictions = [
        {"case_id": "c1", "findings": [
            {"mode": "reasoning_action_mismatch", "sequence": 7,
             "confidence": 0.85, "evidence_refs": ["seq:7"]},
        ]},
        {"case_id": "c2", "findings": [
            {"mode": "no_progress", "sequence": 5,
             "confidence": 0.3, "evidence_refs": []},
        ]},
    ]
    report = evaluate_judge_predictions(cases, predictions)
    assert report["schema"] == "judge-calibration-v1"
    assert report["case_count"] == 3
    assert report["exact_accuracy"] == round(1 / 3, 4)
    assert report["mode_accuracy"] == round(1 / 3, 4)
    assert report["step_accuracy"] == round(1 / 3, 4)
    assert report["true_positive"] == 1
    assert report["false_positive"] == 1
    assert report["false_negative"] == 2
    assert report["precision"] == 0.5
    assert report["recall"] == round(1 / 3, 4)
    assert report["evidence_grounding_rate"] == 0.5
    assert report["confidence_bins"]["0.8-1.0"]["accuracy"] == 1.0
    assert report["confidence_bins"]["0.2-0.4"]["accuracy"] == 0.0
    assert report["per_mode"]["reasoning_action_mismatch"]["accuracy"] == 1.0
    assert report["per_mode"]["goal_drift"]["accuracy"] == 0.0
    assert len(report["cases"]) == 3


def test_judge_proposed_constraints_deterministic_validation() -> None:
    from krelcode.state.session.task_recovery import validate_judge_constraints

    events = _span_analysis_events() + [
        _ev(6, "run_finished", "run", payload={"status": "ok"}),
    ]
    proposals = [
        {"constraint_id": "c-start", "kind": "event_present",
         "event_name": "tool_call_completed"},
        {"constraint_id": "c-absent", "kind": "event_absent",
         "event_name": "run_failed"},
        {"constraint_id": "c-field", "kind": "field_equals",
         "event_name": "tool_call_completed", "field": "is_error", "value": False},
        {"constraint_id": "c-tool", "kind": "tool_name_absent",
         "tool_name": "write_file"},
        {"constraint_id": "c-num", "kind": "numeric_bound",
         "event_name": "knowledge_loaded", "field": "query_chars",
         "min": 1, "max": 100},
        {"constraint_id": "c-unknown", "kind": "field_equals",
         "event_name": "tool_call_completed", "field": "does_not_exist"},
        {"constraint_id": "c-bad", "kind": "made_up_kind"},
    ]
    report = validate_judge_constraints(proposals, events)
    assert report["schema"] == "judge-constraint-validation-v1"
    by_id = {item["constraint_id"]: item for item in report["results"]}
    assert by_id["c-start"]["verdict"] == "passed"
    assert by_id["c-absent"]["verdict"] == "passed"
    assert by_id["c-field"]["verdict"] == "passed"
    assert by_id["c-tool"]["verdict"] == "passed"
    assert by_id["c-num"]["verdict"] == "passed"
    assert by_id["c-unknown"]["verdict"] == "unknown"
    assert [item["constraint_id"] for item in report["rejected_constraints"]] == ["c-bad"]
    assert report["summary"] == {"passed": 5, "violated": 0, "unknown": 1}
    assert by_id["c-start"]["evidence"] == ["seq:4"]

    violated = validate_judge_constraints([
        {"constraint_id": "c-fail", "kind": "event_absent", "event_name": "knowledge_loaded"},
    ], events)
    assert violated["results"][0]["verdict"] == "violated"


def test_judge_calibration_http_action(tmp_path: Path) -> None:
    _write_run(tmp_path, _events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        body = {
            "action": "judge_calibration",
            "cases": [{"case_id": "c1", "expected_mode": "reasoning_action_mismatch",
                       "expected_sequence": 7}],
            "predictions": [{"case_id": "c1", "findings": [
                {"mode": "reasoning_action_mismatch", "sequence": 7,
                 "confidence": 0.9, "evidence_refs": ["seq:7"]}]}],
        }
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["schema"] == "judge-calibration-v1"
        assert result["exact_accuracy"] == 1.0
        constraints_body = {
            "action": "validate_judge_constraints",
            "proposals": [{"constraint_id": "c1", "kind": "event_present",
                           "event_name": "run_failed"}],
        }
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            data=json.dumps(constraints_body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["schema"] == "judge-constraint-validation-v1"
        assert result["results"][0]["verdict"] == "passed"
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def test_multi_judge_consensus_aggregation() -> None:
    from krelcode.state.session.checkpoint import aggregate_judge_reports

    reports = [
        {"provider": "judge-a", "findings": [
            {"mode": "reasoning_action_mismatch", "sequence": 7, "span_id": "s7",
             "confidence": 0.9, "evidence_refs": ["seq:7"], "rationale": "a"},
            {"mode": "goal_drift", "sequence": 9, "span_id": "s9",
             "confidence": 0.6, "evidence_refs": ["seq:9"], "rationale": "a"},
        ], "ranked_root_causes": [
            {"mode": "reasoning_action_mismatch", "sequence": 7,
             "confidence": 0.85, "evidence_refs": ["seq:7"], "reason": "root a"},
        ]},
        {"provider": "judge-b", "findings": [
            {"mode": "reasoning_action_mismatch", "sequence": 7, "span_id": "s7",
             "confidence": 0.7, "evidence_refs": ["seq:7", "span:s7"], "rationale": "b"},
        ], "ranked_root_causes": [
            {"mode": "reasoning_action_mismatch", "sequence": 7,
             "confidence": 0.75, "evidence_refs": ["seq:7"], "reason": "root b"},
        ]},
        {"provider": "judge-c", "findings": [
            {"mode": "prompt_context", "sequence": 3, "span_id": "s3",
             "confidence": 0.5, "evidence_refs": ["seq:3"], "rationale": "c"},
        ], "ranked_root_causes": []},
    ]
    report = aggregate_judge_reports("run-views", reports)
    assert report["schema"] == "multi-judge-consensus-v1"
    assert report["provider_count"] == 3
    assert report["providers"] == ["judge-a", "judge-b", "judge-c"]
    assert report["consensus_threshold"] == 2
    assert report["unanimous"] is False
    assert report["provenance"]["authoritative"] is False
    assert report["view"]["view_kind"] == "derived"
    consensus = report["consensus_findings"]
    assert len(consensus) == 1
    assert consensus[0]["mode"] == "reasoning_action_mismatch"
    assert consensus[0]["providers"] == ["judge-a", "judge-b"]
    assert consensus[0]["agreement"] == round(2 / 3, 3)
    assert consensus[0]["avg_confidence"] == 0.8
    assert consensus[0]["evidence_refs"] == ["seq:7", "span:s7"]
    disputed = report["disputed_findings"]
    assert {item["mode"] for item in disputed} == {"goal_drift", "prompt_context"}
    ranked = report["ranked_root_causes"]
    assert ranked[0]["mode"] == "reasoning_action_mismatch"
    assert ranked[0]["agreement"] == round(2 / 3, 3)


def test_judge_calibration_from_regression_cases_and_http_multi(tmp_path: Path) -> None:
    from krelcode.state.session.task_recovery import (
        load_judge_calibration_from_regression_cases,
    )

    _write_run(tmp_path, _events())
    directory = tmp_path / ".krelcode" / "observability" / "regression-cases"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "case-1.json").write_text(json.dumps({
        "schema": "regression-case-v1",
        "case_id": "case-1",
        "diagnosis": {"critical": {"mode": "side_effect_unknown", "sequence": 7}},
        "judge_report": {"findings": [{
            "mode": "side_effect_unknown", "sequence": 7,
            "confidence": 0.9, "evidence_refs": ["seq:7"]}]},
    }), encoding="utf-8")
    report = load_judge_calibration_from_regression_cases(tmp_path)
    assert report["source"] == "regression_cases"
    assert report["case_count"] == 1
    assert report["exact_accuracy"] == 1.0

    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            data=json.dumps({"action": "judge_calibration", "source": "regression_cases"}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            calibrated = json.loads(response.read().decode("utf-8"))
        assert calibrated["source"] == "regression_cases"
        assert calibrated["case_count"] == 1

        reports = [
            {"provider": "a", "findings": [
                {"mode": "reasoning_action_mismatch", "sequence": 7,
                 "confidence": 0.8, "evidence_refs": ["seq:7"]}]},
            {"provider": "b", "findings": [
                {"mode": "reasoning_action_mismatch", "sequence": 7,
                 "confidence": 0.6, "evidence_refs": ["seq:7"]}]},
        ]
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            data=json.dumps({"action": "multi_judge", "reports": reports}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            consensus = json.loads(response.read().decode("utf-8"))
        assert consensus["schema"] == "multi-judge-consensus-v1"
        assert consensus["unanimous"] is True
        assert consensus["consensus_findings"][0]["agreement"] == 1.0
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def test_parallel_judges_timeout_degrade_and_http_ui(tmp_path: Path) -> None:
    from krelcode.state.session.judge import (
        RubricJudgeProvider,
        StrictRubricJudgeProvider,
        run_parallel_judges,
    )

    _write_run(tmp_path, _events())
    fast = run_parallel_judges(
        tmp_path, [RubricJudgeProvider(), StrictRubricJudgeProvider()],
        "run-views", _events(), timeout_seconds=2.0)
    assert fast["schema"] == "multi-judge-consensus-v1"
    assert fast["provider_count"] == 2
    assert fast["provenance"]["authoritative"] is False
    assert fast["view"]["view_kind"] == "derived"
    parallel = fast["parallel"]
    assert parallel["succeeded"] == 2 and parallel["failed"] == 0
    assert parallel["timed_out"] == 0 and fast["degraded"] is False

    class Slow:
        name = "slow-judge"
        def judge(self, packet):
            time.sleep(0.2)
            return {"findings": [], "ranked_root_causes": []}

    degraded = run_parallel_judges(
        tmp_path, [RubricJudgeProvider(), Slow()],
        "run-views", _events(), timeout_seconds=0.02)
    assert degraded["degraded"] is True
    assert degraded["parallel"]["succeeded"] == 1
    assert degraded["parallel"]["timed_out"] == 1
    assert any(row["timed_out"] for row in degraded["parallel"]["results"])

    class Broken:
        name = "broken-judge"
        def judge(self, packet):
            raise RuntimeError("judge down")

    failed = run_parallel_judges(
        tmp_path, [Broken()], "run-views", _events(), timeout_seconds=1.0)
    assert failed["degraded"] is True
    assert failed["parallel"]["failed"] == 1
    assert failed["consensus_findings"] == []

    from krelcode.state.session.judge import DiagnosisJudgeService
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN, judge_service=DiagnosisJudgeService(tmp_path, enabled=True))
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-views/failure-diagnosis?token={TOKEN}",
            data=json.dumps({"action": "parallel_judge", "timeout_seconds": 2}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["schema"] == "multi-judge-consensus-v1"
        assert result["parallel"]["provider_count"] == 2
        assert result["parallel"]["succeeded"] == 2
        assert result["degraded"] is False
        assert result["provenance"]["authoritative"] is False
        assert result["view"]["view_kind"] == "derived"
    finally:
        instance.shutdown()
        thread.join(timeout=5)

    html = (Path(__file__).resolve().parents[1]
            / "src/krelcode/interfaces/webui/static/index.html").read_text(encoding="utf-8")
    script = (Path(__file__).resolve().parents[1]
              / "src/krelcode/interfaces/webui/static/app.js").read_text(encoding="utf-8")
    assert 'id="fc-run-parallel-judge"' in html
    assert 'id="fc-judge-consensus"' in html
    assert "renderJudgeConsensus" in script and "parallel_judge" in script
