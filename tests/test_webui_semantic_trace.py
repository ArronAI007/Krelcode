"""WebUI semantic trace projection from persisted observability events."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.contracts.audit import (
    RuntimeSideEffectEvidence,
    RuntimeSideEffectKind,
)
from krelcode.decision.governance.audit.audit import ComplianceAuditor
from krelcode.decision.governance.audit.audit_archive import AuditArchive
from krelcode.decision.governance.audit.runtime_evidence import runtime_evidence_adapter
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.interfaces.webui.store import DashboardStore


def test_dashboard_store_builds_semantic_trace(tmp_path: Path) -> None:
    store = DashboardStore(
        tmp_path,
        audit_reader=AuditArchive(
            tmp_path / ".krelcode" / "audit" / "audit.jsonl"),
    )
    run_dir = tmp_path / ".krelcode" / "observability" / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    manifest = RunManifest(
        run_id="run-1",
        started_at=1.0,
        workspace_root=str(tmp_path),
        code_version="test",
        provider="mock",
        model="mock",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    )
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8")

    def envelope(
        sequence: int,
        timestamp: float,
        name: str,
        kind: str,
        payload: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return EventEnvelope(
            run_id="run-1",
            sequence=sequence,
            timestamp=timestamp,
            source_timestamp=timestamp,
            observed_at=timestamp,
            event_id=f"event-{sequence}",
            trace_id="a" * 32,
            kind=kind,
            name=name,
            payload=payload or {},
        ).to_dict()

    rows = [
        envelope(1, 1.0, "run_started", "run", {
            "workflow": {
                "id": "bug-fix",
                "title": "Bug fix",
                "task_type": "bug_fix",
            },
        }),
        envelope(2, 1.1, "step_started", "step", {"step": 1}),
        envelope(3, 2.0, "tool_call_started", "tool", {
            "tool_call": {"id": "tool-1", "name": "read_file"},
        }),
        envelope(4, 2.5, "tool_call_completed", "tool", {
            "tool_call": {"id": "tool-1", "name": "read_file"},
            "is_error": False,
            "execution": {
                "status": "success",
                "started_at": 2.1,
                "ended_at": 2.5,
            },
        }),
        envelope(5, 3.0, "run_finished", "run"),
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )
    auditor = ComplianceAuditor(
        tmp_path / ".krelcode" / "audit" / "audit.jsonl",
        enabled=True,
        required=True,
    )
    runtime_evidence_adapter(auditor, high_assurance=True).record(
        RuntimeSideEffectEvidence(
            evidence_id="os-1",
            backend="test-os",
            kind=RuntimeSideEffectKind.FILE_READ,
            run_id="run-1",
            tool_call_id="tool-1",
            path="README.md",
            occurred_at=2.4,
            observed_at=2.45,
        ))

    trace = store.semantic_trace("run-1")

    assert trace["trace_id"] == "a" * 32
    root = trace["tree"][0]
    assert root["kind"] == "RUN"
    assert root["children"][0]["kind"] == "ENTRY"
    assert root["children"][0]["children"][0]["kind"] == "AGENT"
    workflow = root["children"][0]["children"][0]["children"][0]
    step = workflow["children"][0]
    tool = step["children"][0]
    assert workflow["kind"] == "WORKFLOW"
    assert step["kind"] == "STEP"
    assert tool["kind"] == "TOOL"
    assert tool["started_at"] == 2.1

    observation = store.record_visible_output("run-1", {
        "kind": "progress",
        "event_id": "event-2",
        "sequence": 2,
        "observed_at": 1.2,
        "source": "webui",
    })
    health = store.execution_health("run-1")
    diagnosis = store.tool_execution_diagnosis("run-1")

    assert observation["run_id"] == "run-1"
    assert health["run_id"] == "run-1"
    assert health["result"]["runtime_status"] == "succeeded"
    assert health["latency"]["visibility_basis"] == "client_ack"
    assert round(health["latency"]["first_visible_progress_ms"]) == 200
    assert health["session_usage"]["scope"] == "session"
    assert diagnosis["run_id"] == "run-1"
    assert diagnosis["tool_count"] == 1
    assert diagnosis["tools"][0]["tool_name"] == "read_file"
    assert diagnosis["coverage"]["read_only"] is True
    assert diagnosis["coverage"]["os_side_effects"] == "verified"
    assert diagnosis["tools"][0]["side_effects"][0]["evidence_id"] == "os-1"


def test_semantic_trace_survives_events_sharing_a_tool_span_id(
    tmp_path: Path,
) -> None:
    """真实故障回归：安全决策事件带着工具 span 的 span_id 时不能 500。

    投影器给事件打的是"当前 trace span"；语义层如果直接拿它当语义 span id，
    安全决策 span 就会和工具 span 撞 id 并自引用父节点，建树无限递归。
    """
    store = DashboardStore(tmp_path)
    run_dir = tmp_path / ".krelcode" / "observability" / "runs" / "run-2"
    run_dir.mkdir(parents=True)
    manifest = RunManifest(
        run_id="run-2",
        started_at=1.0,
        workspace_root=str(tmp_path),
        code_version="test",
        provider="mock",
        model="mock",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    )
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8")
    shared = "8b49a3323ec0f180"

    def envelope(sequence: int, timestamp: float, name: str, kind: str,
                 payload: dict[str, object] | None = None) -> dict[str, object]:
        return EventEnvelope(
            run_id="run-2",
            sequence=sequence,
            timestamp=timestamp,
            source_timestamp=timestamp,
            observed_at=timestamp,
            event_id=f"event-{sequence}",
            trace_id="b" * 32,
            span_id=shared if sequence in {3, 4} else "",
            kind=kind,
            name=name,
            payload=payload or {},
        ).to_dict()

    rows = [
        envelope(1, 1.0, "run_started", "run", {"task_id": "task-1"}),
        envelope(2, 1.1, "step_started", "step", {"step": 1}),
        envelope(3, 1.2, "tool_call_started", "tool", {
            "tool_call": {"id": "tool-1", "name": "read_file"},
        }),
        envelope(4, 1.25, "security_decision_recorded", "permission", {
            "tool_call_id": "tool-1",
            "security": {"decision": "allow", "trace_id": "b" * 32},
        }),
        envelope(5, 1.3, "run_finished", "run"),
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    payload = store.semantic_trace("run-2")

    ids = [span["span_id"] for span in payload["spans"]]
    assert len(ids) == len(set(ids))
    assert all(
        span["parent_span_id"] != span["span_id"]
        for span in payload["spans"])
    # 建树成功且安全决策成为工具 span 的子节点
    def walk(nodes):
        for node in nodes:
            yield node
            yield from walk(node.get("children", []))

    kinds = {node["kind"] for node in walk(payload["tree"])}
    assert {"TOOL", "GUARDRAIL"} <= kinds
