"""Scoped audit entity queries and Session/Task timelines."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Optional

from ..contracts.audit import (
    AuditEntityQuery,
    AuditEvidenceRef,
    AuditTimeline,
    AuditTimelineEntry,
)
from ..contracts.storage_scope import StorageAccessScope
from .audit import AuditError, verify_audit_file


_CORRELATION_FIELDS = (
    "tenant_id",
    "principal_id",
    "session_id",
    "task_id",
    "business_task_id",
    "run_id",
    "agent_id",
    "delegation_id",
    "tool_call_id",
    "artifact_id",
    "environment_id",
    "trace_id",
    "event_id",
    "turn_id",
    "call_id",
    "attempt_id",
)

class AuditArchive:
    """Read one verified append-only audit chain without mutating it."""

    def __init__(
        self,
        path: Path,
        *,
        hmac_key: Optional[bytes] = None,
    ) -> None:
        self.path = Path(path)
        self.hmac_key = hmac_key

    def query(
        self,
        query: AuditEntityQuery,
        *,
        scope: StorageAccessScope | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        records, _ = self._verified_records(scope)
        matched = [
            record for record in records
            if _matches(record, query)
        ]
        return tuple(matched[-query.limit:])

    def timeline(
        self,
        query: AuditEntityQuery,
        *,
        scope: StorageAccessScope | None = None,
    ) -> AuditTimeline:
        records, chain_valid = self._verified_records(scope)
        if not chain_valid:
            raise AuditError("审计链完整性校验失败")
        matched = [
            record for record in records
            if _matches(record, query)
        ]
        entries = tuple(
            _timeline_entry(record)
            for record in matched[-query.limit:]
        )
        return AuditTimeline(
            query=query,
            entries=entries,
            chain_valid=True,
            total_matches=len(matched),
        )

    def entity_records(
        self,
        *,
        kind: str,
        entity_id: str,
        scope: StorageAccessScope | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        name = str(kind or "").strip()
        if name not in {
            "session_id", "task_id", "run_id", "agent_id", "tool_call_id",
            "delegation_id", "call_id", "attempt_id", "artifact_id",
            "environment_id", "verifier_id", "context_manifest_id",
            "principal_id", "tenant_id",
        }:
            raise ValueError(f"不支持的审计实体类型: {kind}")
        return self.query(
            AuditEntityQuery(
                tenant_id=entity_id if name == "tenant_id" else "",
                principal_id=entity_id if name == "principal_id" else "",
                session_id=entity_id if name == "session_id" else "",
                task_id=entity_id if name == "task_id" else "",
                run_id=entity_id if name == "run_id" else "",
                agent_id=entity_id if name == "agent_id" else "",
                delegation_id=(
                    entity_id if name == "delegation_id" else ""),
                tool_call_id=entity_id if name == "tool_call_id" else "",
                call_id=entity_id if name == "call_id" else "",
                attempt_id=entity_id if name == "attempt_id" else "",
                artifact_id=entity_id if name == "artifact_id" else "",
                environment_id=(
                    entity_id if name == "environment_id" else ""),
                verifier_id=entity_id if name == "verifier_id" else "",
                context_manifest_id=(
                    entity_id if name == "context_manifest_id" else ""),
                limit=50_000,
            ),
            scope=scope,
        )

    def _verified_records(
        self,
        scope: StorageAccessScope | None,
    ) -> tuple[tuple[Mapping[str, object], ...], bool]:
        if scope is None:
            scope = StorageAccessScope()
        scope.validate()
        if not self.path.is_file():
            return (), False
        verification = verify_audit_file(
            self.path, hmac_key=self.hmac_key)
        if not verification.valid:
            raise AuditError(
                f"审计日志完整性校验失败: {verification.first_error}")
        records: list[Mapping[str, object]] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                raw = json.loads(line)
                if not isinstance(raw, Mapping):
                    continue
                if not scope.allows(_scope_values(raw)):
                    continue
                records.append(raw)
        return tuple(records), True


def audit_evidence_ref(
    record: Mapping[str, object],
) -> AuditEvidenceRef:
    event_id = str(record.get("event_id") or "")
    return AuditEvidenceRef(
        evidence_id=event_id or f"audit-seq-{record.get('seq', 0)}",
        source="audit",
        audit_sequence=int(str(record.get("seq") or 0)),
        audit_hash=str(record.get("hash") or ""),
        trace_id=str(record.get("trace_id") or ""),
        event_id=event_id,
        observed_at=float(str(
            record.get("observed_at") or record.get("ts") or 0.0)),
        digest=str(record.get("hash") or ""),
    )


def audit_correlation(
    record: Mapping[str, object],
) -> dict[str, str]:
    output: dict[str, str] = {}
    data = record.get("data")
    for name in _CORRELATION_FIELDS:
        value = record.get(name)
        if value in (None, ""):
            value = data.get(name) if isinstance(data, Mapping) else ""
        text = str(value or "").strip()
        if text:
            output[name] = text
    output.setdefault(
        "principal_id", str(record.get("principal") or "").strip())
    output.setdefault(
        "tenant_id",
        str(record.get("tenant_id") or record.get("org") or "").strip(),
    )
    output = {
        key: value for key, value in output.items() if value
    }
    return output


def audit_record_entities(
    record: Mapping[str, object],
) -> tuple[tuple[str, str], ...]:
    correlation = audit_correlation(record)
    return tuple(
        (name, correlation[name])
        for name in (
            "tenant_id", "principal_id", "session_id", "task_id", "run_id",
            "agent_id", "delegation_id", "tool_call_id", "call_id",
            "attempt_id", "artifact_id", "environment_id", "verifier_id",
            "context_manifest_id",
        )
        if correlation.get(name)
    )


def _matches(
    record: Mapping[str, object],
    query: AuditEntityQuery,
) -> bool:
    observed_at = float(str(
        record.get("observed_at") or record.get("ts") or 0.0))
    if query.started_at and observed_at < query.started_at:
        return False
    if query.ended_at and observed_at > query.ended_at:
        return False
    record_type = str(record.get("type") or "")
    if query.event_type and record_type != query.event_type:
        return False
    correlation = audit_correlation(record)
    for name in (
        "tenant_id", "principal_id", "session_id", "task_id", "run_id",
        "agent_id", "delegation_id", "tool_call_id", "call_id",
        "attempt_id", "artifact_id", "environment_id", "verifier_id",
        "context_manifest_id",
    ):
        expected = str(getattr(query, name) or "")
        if expected and correlation.get(name) != expected:
            return False
    return True


def _scope_values(record: Mapping[str, object]) -> dict[str, str]:
    correlation = audit_correlation(record)
    return {
        "tenant_id": correlation.get("tenant_id", ""),
        "organization_id": str(record.get("org") or ""),
        "principal_id": (
            correlation.get("principal_id")
            or str(record.get("principal") or "")),
        "session_id": correlation.get("session_id", ""),
        "task_id": correlation.get("task_id", ""),
        "execution_id": correlation.get("run_id", ""),
        "agent_id": correlation.get("agent_id", ""),
    }


def _timeline_entry(
    record: Mapping[str, object],
) -> AuditTimelineEntry:
    data = record.get("data")
    record_type = str(record.get("type") or "")
    return AuditTimelineEntry(
        sequence=int(str(record.get("seq") or 0)),
        record_type=record_type,
        observed_at=float(str(
            record.get("observed_at") or record.get("ts") or 0.0)),
        actor=str(record.get("principal") or ""),
        summary=_summary(record_type, data),
        correlation=audit_correlation(record),
        evidence=audit_evidence_ref(record),
    )


def _summary(record_type: str, data: object) -> str:
    values = data if isinstance(data, Mapping) else {}
    if record_type in {"model_attempt", "model_response"}:
        return " ".join(filter(None, (
            str(values.get("provider") or ""),
            str(values.get("model") or ""),
            str(values.get("outcome") or ""),
            str(values.get("status") or ""),
        )))
    if record_type == "retrieval_loaded":
        return (
            f"retrieval docs={len(_list(values.get('document_ids')))} "
            f"chunks={len(_list(values.get('chunk_ids')))}"
        )
    if record_type in {"memory_loaded", "memory_written"}:
        return " ".join(filter(None, (
            str(values.get("action") or "loaded"),
            str(values.get("scope") or ""),
            str(values.get("memory_id") or ""),
        )))
    if record_type == "tool_result":
        return f"tool={values.get('tool', '')} error={values.get('is_error', '')}"
    if record_type in {"security_decision", "permission_denied"}:
        return " ".join(filter(None, (
            str(values.get("tool") or ""),
            str(values.get("reason") or ""),
        )))
    if record_type == "runtime_side_effect":
        return " ".join(filter(None, (
            str(values.get("kind") or ""),
            str(values.get("path") or values.get("target") or ""),
        )))
    return record_type


def _list(value: object) -> Sequence[object]:
    return value if isinstance(value, (list, tuple)) else ()


__all__ = [
    "AuditArchive",
    "audit_correlation",
    "audit_evidence_ref",
    "audit_record_entities",
]
