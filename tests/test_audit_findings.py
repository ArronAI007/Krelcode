"""Audit facts, findings, investigation timelines and runtime evidence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.contracts.audit import (
    AuditDispositionStatus,
    AuditEntityQuery,
    AuditFindingStatus,
    RuntimeSideEffectEvidence,
    RuntimeSideEffectKind,
)
from krelcode.contracts.content_capture import ContentCapturePolicy
from krelcode.contracts.storage_scope import StorageAccessScope
from krelcode.core.events import EventBus, LLMAttemptCompleted, LLMResponseReceived, RunStarted, SubagentFinished, SubagentSpawned, ToolCallCompleted
from krelcode.core.context_events import KnowledgeLoaded, MemoryLoaded, MemoryWritten
from krelcode.core.messages import Message, ToolCall
from krelcode.core.redact import SecretRedactor
from krelcode.decision.governance.audit.audit import AuditError, ComplianceAuditor
from krelcode.decision.governance.audit.audit_archive import AuditArchive
from krelcode.decision.governance.audit.audit_findings import AuditFindingStore
from krelcode.decision.governance.audit.runtime_evidence import RuntimeSideEffectEvidenceAdapter, runtime_evidence_adapter
from krelcode.decision.local_policy import LocalPolicy


def _auditor(path: Path, *, capture: str = "enterprise") -> ComplianceAuditor:
    return ComplianceAuditor(
        path,
        organization="org",
        tenant_id="tenant-1",
        principal="user-1",
        session_id="session-1",
        capture_policy=ContentCapturePolicy.profile_defaults(capture),
        enabled=True,
        required=True,
    )


def _records(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_extended_audit_facts_cover_model_retrieval_memory_and_subagent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.jsonl"
    auditor = _auditor(path)
    bus = EventBus()
    auditor.attach(bus)

    async def emit() -> None:
        await bus.emit(RunStarted(
            "inspect repository",
            task_id="task-1",
            business_task_id="business-1",
            runtime_execution_id="run-1",
            session_id="session-1",
            turn_id="turn-1",
        ))
        await bus.emit(LLMAttemptCompleted(
            call_id="call-1",
            attempt_id="attempt-1",
            attempt_index=0,
            provider="mock",
            model="mock-model",
            outcome="completed",
            input_tokens=10,
            output_tokens=4,
            actual_cost_usd=0.01,
            usage_source="provider",
            settlement_status="settled",
        ))
        await bus.emit(LLMResponseReceived(
            Message.assistant("sensitive response"),
            call_id="call-1",
            attempt_id="attempt-1",
            session_id="session-1",
            turn_id="turn-1",
        ))
        await bus.emit(KnowledgeLoaded(
            document_ids=("doc-1",),
            chunk_ids=("chunk-1",),
            sources=("workspace",),
            query_digest="q" * 64,
        ))
        await bus.emit(MemoryLoaded(
            entry_ids=("memory-1",),
            principal_id="user-1",
        ))
        await bus.emit(MemoryWritten(
            memory_id="memory-2",
            action="added",
            scope="project",
            kind="fact",
            source="auto",
        ))
        await bus.emit(SubagentSpawned(
            agent_id="a1",
            task="inspect tests",
            delegation_id="delegation-1",
            parent_task_id="task-1",
            parent_turn_id="turn-1",
            parent_session_id="session-1",
            parent_tool_call_id="spawn-1",
            contract_hash="contract-1",
        ))
        await bus.emit(SubagentFinished(
            agent_id="a1",
            status="completed",
            preview="done",
            delegation_id="delegation-1",
            accepted=True,
        ))

    asyncio.run(emit())
    by_type = {
        str(record["type"]): record for record in _records(path)
    }

    assert by_type["model_attempt"]["call_id"] == "call-1"
    assert by_type["model_attempt"]["data"]["input_tokens"] == 10
    assert by_type["model_response"]["data"]["content"] == ""
    assert by_type["model_response"]["data"]["content_chars"] == 18
    assert by_type["retrieval_loaded"]["data"]["document_ids"] == ["doc-1"]
    assert by_type["memory_loaded"]["data"]["entry_ids"] == ["memory-1"]
    assert by_type["memory_written"]["data"]["memory_id"] == "memory-2"
    assert by_type["subagent_spawned"]["agent_id"] == "a1"
    assert by_type["subagent_spawned"]["delegation_id"] == "delegation-1"
    assert by_type["subagent_finished"]["data"]["accepted"] is True
    assert by_type["user_input"]["task_id"] == "task-1"
    assert by_type["user_input"]["data"]["content"] == ""


def test_entity_query_and_timeline_use_verified_evidence(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.jsonl"
    auditor = _auditor(path)
    auditor.record(
        "tool_result",
        {
            "tool": "write_file",
            "tool_call_id": "tool-1",
            "is_error": False,
            "execution": {"side_effect_observed": True},
        },
        correlation={
            "tenant_id": "tenant-1",
            "session_id": "session-1",
            "task_id": "task-1",
            "tool_call_id": "tool-1",
            "agent_id": "a1",
        },
        timestamp=10.0,
        observed_at=10.1,
    )
    auditor.record(
        "artifact_changed",
        {
            "artifact_id": "artifact-1",
            "status": "committed",
        },
        correlation={
            "tenant_id": "tenant-1",
            "session_id": "session-1",
            "task_id": "task-1",
            "artifact_id": "artifact-1",
        },
        timestamp=11.0,
        observed_at=11.1,
    )
    archive = AuditArchive(path)
    scope = StorageAccessScope(
        tenant_id="tenant-1",
        session_id="session-1",
        strict=True,
        required_fields=("tenant_id", "session_id"),
    )

    records = archive.query(
        AuditEntityQuery(task_id="task-1"), scope=scope)
    timeline = archive.timeline(
        AuditEntityQuery(session_id="session-1"), scope=scope)

    assert [record["type"] for record in records] == [
        "tool_result", "artifact_changed"]
    assert timeline.chain_valid is True
    assert timeline.total_matches == 2
    assert timeline.entries[0].correlation["tool_call_id"] == "tool-1"
    assert timeline.entries[0].evidence is not None
    assert timeline.entries[0].evidence.audit_sequence == records[0]["seq"]


def test_audit_cli_entity_focus_parses_stable_ids() -> None:
    from krelcode.scheduling.entrypoints.main import _audit_entity_query

    query = _audit_entity_query(
        "session_id=session-1,task_id=task-1,tool_call_id=tool-1,"
        "call_id=call-1,attempt_id=attempt-1"
    )

    assert query.session_id == "session-1"
    assert query.task_id == "task-1"
    assert query.tool_call_id == "tool-1"
    assert query.call_id == "call-1"
    assert query.attempt_id == "attempt-1"


def test_audit_cli_timeline_and_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from krelcode.scheduling.entrypoints import main as entrypoint

    path = tmp_path / "audit.jsonl"
    auditor = _auditor(path)
    auditor.record(
        "security_decision",
        {
            "security": {
                "decision": "deny",
                "reason": "DelegationContract 超出父权限",
            },
        },
        correlation={
            "tenant_id": "tenant-1",
            "session_id": "session-1",
            "task_id": "task-1",
        },
        timestamp=1.0,
        observed_at=1.0,
    )
    policy = LocalPolicy.from_mapping({
        "enabled": True,
        "organization": "org",
        "policy_version": "v1",
        "audit": {
            "enabled": True,
            "required": True,
            "path": str(path),
        },
    })
    monkeypatch.setattr(
        entrypoint,
        "_load_config_and_policy",
        lambda _args: (SimpleNamespace(), policy),
    )

    def args(action: str, target: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            action=action,
            target=target,
            workspace=str(tmp_path),
            config=None,
            focus="session_id=session-1,task_id=task-1",
            audit_output=None,
            audit_disposition=None,
            audit_owner=None,
            audit_reason=None,
            audit_verified=None,
        )

    assert entrypoint._run_audit(args("timeline", str(path))) == 0
    timeline_output = capsys.readouterr().out
    assert "security_decision" in timeline_output

    assert entrypoint._run_audit(args("evaluate", str(path))) == 0
    assert "findings: 1" in capsys.readouterr().out
    assert entrypoint._run_audit(args("findings", str(path))) == 0
    assert "权限边界扩张" in capsys.readouterr().out


def test_findings_rules_and_disposition_verification(
    tmp_path: Path,
) -> None:
    audit_path = tmp_path / "audit.jsonl"
    auditor = _auditor(audit_path)
    denied_call = ToolCall("tool-denied", "write_file", {"path": "secret.txt"})
    auditor.record(
        "security_decision",
        {
            "tool_call_id": "tool-denied",
            "security": {
                "decision": "deny",
                "reason": "DelegationContract 超出父权限",
            },
        },
        correlation={"tool_call_id": "tool-denied", "task_id": "task-1"},
        timestamp=1.0,
        observed_at=1.0,
    )
    auditor.record(
        "tool_result",
        {
            "tool_call": {"id": denied_call.id, "name": denied_call.name},
            "is_error": False,
            "execution": {"side_effect_observed": True},
        },
        correlation={"tool_call_id": "tool-denied", "task_id": "task-1"},
        timestamp=2.0,
        observed_at=2.0,
    )
    auditor.record(
        "tool_result",
        {
            "tool_call": {"id": "tool-open", "name": "run_command"},
            "is_error": False,
            "execution": {"side_effect_observed": True},
        },
        correlation={"tool_call_id": "tool-open", "task_id": "task-1"},
        timestamp=3.0,
        observed_at=3.0,
    )
    records = AuditArchive(audit_path).query(AuditEntityQuery(task_id="task-1"))
    store = AuditFindingStore(tmp_path / "audit-findings.jsonl")

    findings = store.evaluate(records, high_assurance=True)
    by_rule = {
        item.finding.rule_id: item.finding for item in findings
    }

    assert set(by_rule) == {
        "privilege-boundary-attempt",
        "post-denial-side-effect",
        "unverified-side-effect",
    }
    assert by_rule["post-denial-side-effect"].status is (
        AuditFindingStatus.CONFIRMED)
    assert by_rule["unverified-side-effect"].status is (
        AuditFindingStatus.UNKNOWN)
    assert by_rule["post-denial-side-effect"].evidence_refs
    assert len(
        by_rule["post-denial-side-effect"].evidence_refs[0].audit_hash
    ) == 64
    unknown = by_rule["unverified-side-effect"]
    cleared = store.resolve_finding(
        unknown.finding_id,
        status=AuditFindingStatus.CLEARED,
        analyst="security-team",
        reason="matched a delayed authorization record",
        evidence_refs=unknown.evidence_refs,
    )
    assert cleared.status is AuditFindingStatus.CLEARED
    assert cleared.revision == unknown.revision + 1
    store.evaluate(records, high_assurance=True)
    assert store.get(unknown.finding_id).finding.status is (
        AuditFindingStatus.CLEARED)
    assert len(store.query_findings(
        AuditEntityQuery(task_id="task-1"))) == 3
    target = by_rule["post-denial-side-effect"]
    store.dispose(
        target.finding_id,
        status=AuditDispositionStatus.INVESTIGATING,
        owner="security-team",
    )
    store.dispose(
        target.finding_id,
        status=AuditDispositionStatus.REMEDIATING,
        owner="security-team",
    )
    store.dispose(
        target.finding_id,
        status=AuditDispositionStatus.REMEDIATED,
        owner="security-team",
        reason="permission tightened",
    )
    verification = store.verify(
        target.finding_id,
        verified=True,
        verifier_id="policy-check",
        summary="subsequent attempts remain denied",
    )
    view = store.get(target.finding_id)

    assert verification.verified is True
    assert view.disposition is not None
    assert view.disposition.status is AuditDispositionStatus.VERIFIED
    assert view.verification is not None
    assert view.verification.verifier_id == "policy-check"
    assert store.verify_chain() is True


def test_os_evidence_requires_high_assurance_fail_closed_audit(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.jsonl"
    auditor = _auditor(path)
    with pytest.raises(AuditError, match="高保障"):
        RuntimeSideEffectEvidenceAdapter(auditor, high_assurance=False)
    optional = ComplianceAuditor(
        tmp_path / "optional.jsonl",
        enabled=True,
        required=False,
    )
    with pytest.raises(AuditError, match="fail-closed"):
        RuntimeSideEffectEvidenceAdapter(optional, high_assurance=True)

    raw_path = tmp_path / "os-evidence.jsonl"
    adapter = runtime_evidence_adapter(
        auditor,
        high_assurance=True,
        raw_path=raw_path,
    )
    adapter.record(RuntimeSideEffectEvidence(
        evidence_id="os-evidence-1",
        backend="enterprise-ebpf",
        kind=RuntimeSideEffectKind.FILE_WRITE,
        task_id="task-1",
        agent_id="a1",
        tool_call_id="tool-1",
        environment_id="env-1",
        path="workspace/app.py",
        occurred_at=10.0,
        observed_at=10.2,
    ))
    adapter.record(RuntimeSideEffectEvidence(
        evidence_id="os-evidence-2",
        backend="enterprise-ebpf",
        kind=RuntimeSideEffectKind.NETWORK_CONNECT,
        task_id="task-1",
        environment_id="env-1",
        target="203.0.113.10:443",
        occurred_at=11.0,
        observed_at=11.2,
    ))

    audit_record = next(
        item for item in _records(path)
        if item["type"] == "runtime_side_effect"
    )
    raw_record = _records(raw_path)[0]
    assert audit_record["tool_call_id"] == "tool-1"
    assert audit_record["data"]["backend"] == "enterprise-ebpf"
    assert raw_record["evidence_id"] == "os-evidence-1"
    findings = AuditFindingStore(
        tmp_path / "findings.jsonl").evaluate(
            AuditArchive(path).query(AuditEntityQuery(task_id="task-1")),
            high_assurance=True,
        )
    rules = {item.finding.rule_id for item in findings}
    assert "unverified-side-effect" in rules
    assert "unattributed-os-side-effect" in rules
