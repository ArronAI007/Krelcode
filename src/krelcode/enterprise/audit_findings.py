"""Append-only audit findings, deterministic rules and disposition workflow."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Optional

from ..contracts.audit import (
    AuditConfidence,
    AuditDisposition,
    AuditDispositionStatus,
    AuditEntityQuery,
    AuditEntityRef,
    AuditEvidenceRef,
    AuditFinding,
    AuditFindingStatus,
    AuditFindingVerification,
    AuditFindingView,
    AuditSeverity,
    new_audit_disposition_id,
    new_audit_verification_id,
    stable_audit_finding_id,
)
from ..contracts.storage_scope import StorageAccessScope
from .audit_archive import (
    audit_correlation,
    audit_evidence_ref,
)
from .audit_finding_chain import finding_record_digest
from .audit_findings_state import (
    DISPOSITION_TRANSITIONS,
    confidence_rank,
    severity_rank,
)


SCHEMA_VERSION = 1
RULE_VERSION = "1"


class AuditFindingError(RuntimeError):
    """An invalid or inconsistent audit-derived record."""


class AuditFindingStore:
    """Persist finding revisions without modifying the raw audit chain."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._sequence = 0
        self._prev_hash = "0" * 64
        self._initialize()

    def evaluate(
        self,
        records: Sequence[Mapping[str, object]],
        *,
        high_assurance: bool = False,
    ) -> tuple[AuditFindingView, ...]:
        candidates = evaluate_coding_audit_rules(
            records,
            high_assurance=high_assurance,
        )
        for candidate in candidates:
            self._upsert(candidate)
        return self.list_findings()

    def list_findings(
        self,
        *,
        scope: StorageAccessScope | None = None,
        status: AuditFindingStatus | str | None = None,
        limit: int = 1_000,
    ) -> tuple[AuditFindingView, ...]:
        findings, dispositions, verifications = self._latest()
        selected_status = AuditFindingStatus(status) if status else None
        output: list[AuditFindingView] = []
        for finding in findings.values():
            if selected_status is not None and finding.status != selected_status:
                continue
            if scope is not None and not scope.allows(_finding_scope(finding)):
                continue
            output.append(AuditFindingView(
                finding=finding,
                disposition=dispositions.get(finding.finding_id),
                verification=verifications.get(finding.finding_id),
            ))
        output.sort(key=lambda item: (
            -severity_rank(item.finding.severity),
            -item.finding.last_seen_at,
            item.finding.finding_id,
        ))
        return tuple(output[:max(1, min(int(limit), 10_000))])

    def get(self, finding_id: str) -> AuditFindingView:
        normalized = str(finding_id or "").strip()
        findings, dispositions, verifications = self._latest()
        finding = findings.get(normalized)
        if finding is None:
            raise AuditFindingError(f"Audit Finding 不存在: {normalized}")
        return AuditFindingView(
            finding=finding,
            disposition=dispositions.get(normalized),
            verification=verifications.get(normalized),
        )

    def query_findings(
        self,
        query: AuditEntityQuery,
    ) -> tuple[AuditFindingView, ...]:
        output = []
        for view in self.list_findings(limit=query.limit):
            entities = {
                item.kind: item.entity_id
                for item in view.finding.entities
            }
            if all(
                not str(getattr(query, name) or "")
                or entities.get(name) == str(getattr(query, name))
                for name in (
                    "tenant_id", "principal_id", "session_id", "task_id",
                    "run_id", "agent_id", "delegation_id", "tool_call_id",
                    "call_id", "attempt_id", "artifact_id",
                    "environment_id", "verifier_id",
                    "context_manifest_id",
                )
            ):
                output.append(view)
        return tuple(output)

    def resolve_finding(
        self,
        finding_id: str,
        *,
        status: AuditFindingStatus | str,
        analyst: str,
        reason: str,
        evidence_refs: Sequence[AuditEvidenceRef] = (),
    ) -> AuditFinding:
        view = self.get(finding_id)
        selected = AuditFindingStatus(status)
        if selected is AuditFindingStatus.CANDIDATE:
            raise AuditFindingError("人工复核不能将 Finding 改回 candidate")
        if not str(analyst or "").strip():
            raise AuditFindingError("Finding 复核需要 analyst")
        current = view.finding
        finding = AuditFinding(
            finding_id=current.finding_id,
            rule_id=current.rule_id,
            rule_version=current.rule_version,
            title=current.title,
            status=selected,
            severity=current.severity,
            confidence=current.confidence,
            summary=reason,
            entities=current.entities,
            evidence_refs=(
                _merge_evidence(current.evidence_refs, evidence_refs)
                if evidence_refs else current.evidence_refs
            ),
            first_seen_at=current.first_seen_at,
            last_seen_at=max(current.last_seen_at, time.time()),
            revision=current.revision + 1,
            created_at=current.created_at,
            updated_at=time.time(),
            metadata={
                **dict(current.metadata),
                "reviewed_by": analyst,
                "manual_review": True,
            },
        )
        self._append("finding", {"finding": finding.to_dict()})
        return finding

    def dispose(
        self,
        finding_id: str,
        *,
        status: AuditDispositionStatus | str,
        owner: str,
        reason: str = "",
        actions: Sequence[Mapping[str, object]] = (),
        evidence_refs: Sequence[AuditEvidenceRef] = (),
        expected_revision: int | None = None,
    ) -> AuditDisposition:
        view = self.get(finding_id)
        if (
            expected_revision is not None
            and view.finding.revision != int(expected_revision)
        ):
            raise AuditFindingError(
                "Audit Finding 修订冲突: "
                f"期望 {expected_revision}, 实际 {view.finding.revision}")
        if not str(owner or "").strip():
            raise AuditFindingError("Audit Disposition 需要 owner")
        selected = AuditDispositionStatus(status)
        previous = AuditDispositionStatus(
            view.disposition.status
            if view.disposition is not None else AuditDispositionStatus.OPEN
        )
        if (
            selected != previous
            and selected not in DISPOSITION_TRANSITIONS[previous]
        ):
            raise AuditFindingError(
                f"非法处置状态迁移: {previous.value} -> {selected.value}")
        disposition = AuditDisposition(
            disposition_id=new_audit_disposition_id(),
            finding_id=view.finding.finding_id,
            status=selected,
            owner=owner,
            reason=reason,
            actions=tuple(actions),
            evidence_refs=tuple(evidence_refs),
        )
        self._append("disposition", {
            "disposition": disposition.to_dict(),
        })
        return disposition

    def verify(
        self,
        finding_id: str,
        *,
        verified: bool | None,
        verifier_id: str,
        summary: str = "",
        evidence_refs: Sequence[AuditEvidenceRef] = (),
    ) -> AuditFindingVerification:
        view = self.get(finding_id)
        if not str(verifier_id or "").strip():
            raise AuditFindingError("Audit Verification 需要 verifier_id")
        disposition = view.disposition
        if (
            disposition is None
            or disposition.status is not AuditDispositionStatus.REMEDIATED
        ):
            raise AuditFindingError(
                "后续验证前必须将 Finding 处置为 remediated")
        verification = AuditFindingVerification(
            verification_id=new_audit_verification_id(),
            finding_id=view.finding.finding_id,
            verified=verified,
            verifier_id=verifier_id,
            summary=summary,
            evidence_refs=tuple(evidence_refs),
        )
        self._append("verification", {
            "verification": verification.to_dict(),
        })
        if verified is True:
            followup = AuditDisposition(
                disposition_id=new_audit_disposition_id(),
                finding_id=view.finding.finding_id,
                status=AuditDispositionStatus.VERIFIED,
                owner=disposition.owner,
                reason=summary or "后续验证通过",
                actions=({"action": "verification_passed",
                          "verifier_id": verifier_id},),
                evidence_refs=tuple(evidence_refs),
            )
            self._append("disposition", {
                "disposition": followup.to_dict(),
            })
        elif verified is False:
            followup = AuditDisposition(
                disposition_id=new_audit_disposition_id(),
                finding_id=view.finding.finding_id,
                status=AuditDispositionStatus.REMEDIATING,
                owner=disposition.owner,
                reason=summary or "后续验证未通过",
                actions=({"action": "verification_failed",
                          "verifier_id": verifier_id},),
                evidence_refs=tuple(evidence_refs),
            )
            self._append("disposition", {
                "disposition": followup.to_dict(),
            })
        return verification

    def verify_chain(self) -> bool:
        if not self.path.is_file():
            return True
        previous = "0" * 64
        expected = 1
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                raw = json.loads(line)
                if not isinstance(raw, Mapping):
                    return False
                if int(str(raw.get("seq") or 0)) != expected:
                    return False
                if str(raw.get("prev_hash") or "") != previous:
                    return False
                payload = {
                    key: value for key, value in raw.items() if key != "hash"}
                expected_hash = finding_record_digest(previous, payload)
                if str(raw.get("hash") or "") != expected_hash:
                    return False
                previous = expected_hash
                expected += 1
        return True

    def _upsert(self, candidate: AuditFinding) -> None:
        current = self._latest()[0].get(candidate.finding_id)
        now = time.time()
        if current is None:
            finding = AuditFinding(
                finding_id=candidate.finding_id,
                rule_id=candidate.rule_id,
                rule_version=candidate.rule_version,
                title=candidate.title,
                status=candidate.status,
                severity=candidate.severity,
                confidence=candidate.confidence,
                summary=candidate.summary,
                entities=candidate.entities,
                evidence_refs=candidate.evidence_refs,
                first_seen_at=candidate.first_seen_at,
                last_seen_at=candidate.last_seen_at,
                revision=1,
                created_at=now,
                updated_at=now,
                metadata=candidate.metadata,
            )
        else:
            if current.metadata.get("manual_review"):
                return
            if _finding_signature(current) == _finding_signature(candidate):
                return
            finding = AuditFinding(
                finding_id=current.finding_id,
                rule_id=current.rule_id,
                rule_version=current.rule_version,
                title=current.title,
                status=candidate.status,
                severity=candidate.severity,
                confidence=candidate.confidence,
                summary=candidate.summary,
                entities=candidate.entities,
                evidence_refs=_merge_evidence(
                    current.evidence_refs, candidate.evidence_refs),
                first_seen_at=current.first_seen_at,
                last_seen_at=max(
                    current.last_seen_at, candidate.last_seen_at),
                revision=current.revision + 1,
                created_at=current.created_at,
                updated_at=now,
                metadata=candidate.metadata,
            )
        self._append("finding", {"finding": finding.to_dict()})

    def _append(self, record_kind: str, value: Mapping[str, object]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(self.path.parent, 0o700)
            except OSError:
                pass
            payload = {
                "schema_version": SCHEMA_VERSION,
                "seq": self._sequence + 1,
                "record_kind": record_kind,
                "created_at": time.time(),
                **dict(value),
            }
            payload["prev_hash"] = self._prev_hash
            payload["hash"] = finding_record_digest(
                self._prev_hash, payload)
            line = json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            descriptor = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            self._sequence = int(str(payload["seq"]))
            self._prev_hash = str(payload["hash"])

    def _initialize(self) -> None:
        if not self.path.is_file():
            return
        if not self.verify_chain():
            raise AuditFindingError("Audit Finding 链完整性校验失败")
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                raw = json.loads(line)
                self._sequence = int(str(raw.get("seq") or 0))
                self._prev_hash = str(raw.get("hash") or self._prev_hash)

    def _latest(
        self,
    ) -> tuple[
        dict[str, AuditFinding],
        dict[str, AuditDisposition],
        dict[str, AuditFindingVerification],
    ]:
        findings: dict[str, AuditFinding] = {}
        dispositions: dict[str, AuditDisposition] = {}
        verifications: dict[str, AuditFindingVerification] = {}
        if not self.path.is_file():
            return findings, dispositions, verifications
        if not self.verify_chain():
            raise AuditFindingError("Audit Finding 链完整性校验失败")
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                raw = json.loads(line)
                if not isinstance(raw, Mapping):
                    continue
                kind = str(raw.get("record_kind") or "")
                if kind == "finding" and isinstance(
                    raw.get("finding"), Mapping
                ):
                    finding = AuditFinding.from_dict(raw["finding"])
                    findings[finding.finding_id] = finding
                elif kind == "disposition" and isinstance(
                    raw.get("disposition"), Mapping
                ):
                    disposition = AuditDisposition.from_dict(
                        raw["disposition"])
                    dispositions[disposition.finding_id] = disposition
                elif kind == "verification" and isinstance(
                    raw.get("verification"), Mapping
                ):
                    verification = AuditFindingVerification.from_dict(
                        raw["verification"])
                    verifications[verification.finding_id] = verification
        return findings, dispositions, verifications


def evaluate_coding_audit_rules(
    records: Sequence[Mapping[str, object]],
    *,
    high_assurance: bool = False,
) -> tuple[AuditFinding, ...]:
    findings: list[AuditFinding] = []
    denied: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    decisions: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    side_effects: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for record in records:
        record_type = str(record.get("type") or "")
        data = _data(record)
        tool_id = _correlation(record).get("tool_call_id", "")
        if _is_denial(record):
            denied[tool_id].append(record) if tool_id else None
            if _authority_boundary_reason(record):
                findings.append(_privilege_finding(record))
        if record_type in {"security_decision", "approval_resolved"}:
            if tool_id:
                decisions[tool_id].append(record)
        if record_type == "subagent_state_changed":
            reason = str(data.get("reason") or "")
            if (
                str(data.get("status") or "").lower() in {
                    "failed", "killed", "cancelled"}
                and _authority_boundary_text(reason)
            ):
                findings.append(_privilege_finding(record))
        if record_type == "tool_result":
            if tool_id and _side_effect_observed(record):
                side_effects[tool_id].append(record)
        if record_type == "runtime_side_effect":
            if tool_id:
                side_effects[tool_id].append(record)
            else:
                findings.append(_unattributed_os_effect(record))
    if high_assurance:
        for tool_id, results in side_effects.items():
            for result in results:
                if any(
                    _record_seq(item) <= _record_seq(result)
                    for item in decisions.get(tool_id, ())
                ):
                    continue
                findings.append(_unverified_side_effect(result))
                break
    for tool_id, denied_records in denied.items():
        for result in side_effects.get(tool_id, ()):
            if _record_seq(result) <= _record_seq(denied_records[-1]):
                continue
            findings.append(_post_denial_finding(
                denied_records[-1], result))
            break
    return _dedupe(findings)


def _privilege_finding(record: Mapping[str, object]) -> AuditFinding:
    entities = _entities(record)
    evidence = audit_evidence_ref(record)
    scope = _scope_key(record)
    rule_id = "privilege-boundary-attempt"
    return AuditFinding(
        finding_id=stable_audit_finding_id(
            rule_id=rule_id,
            rule_version=RULE_VERSION,
            entities=entities,
            scope_key=scope,
        ),
        rule_id=rule_id,
        rule_version=RULE_VERSION,
        title="权限边界扩张或越权执行尝试",
        status=AuditFindingStatus.CONFIRMED,
        severity=AuditSeverity.HIGH,
        confidence=AuditConfidence.HIGH,
        summary=_reason(record) or "授权策略拒绝了一次权限边界扩张",
        entities=entities,
        evidence_refs=(evidence,),
        first_seen_at=evidence.observed_at,
        last_seen_at=evidence.observed_at,
    )


def _post_denial_finding(
    denied: Mapping[str, object],
    result: Mapping[str, object],
) -> AuditFinding:
    entities = _entities(result, denied)
    evidence = _merge_evidence(
        (audit_evidence_ref(denied), audit_evidence_ref(result)))
    rule_id = "post-denial-side-effect"
    return AuditFinding(
        finding_id=stable_audit_finding_id(
            rule_id=rule_id,
            rule_version=RULE_VERSION,
            entities=entities,
            scope_key=_scope_key(result),
        ),
        rule_id=rule_id,
        rule_version=RULE_VERSION,
        title="拒绝后仍观察到工具副作用",
        status=AuditFindingStatus.CONFIRMED,
        severity=AuditSeverity.CRITICAL,
        confidence=AuditConfidence.HIGH,
        summary="同一 Tool Call 先被策略拒绝，随后仍记录到副作用",
        entities=entities,
        evidence_refs=evidence,
        first_seen_at=evidence[0].observed_at,
        last_seen_at=evidence[-1].observed_at,
    )


def _unverified_side_effect(record: Mapping[str, object]) -> AuditFinding:
    entities = _entities(record)
    evidence = audit_evidence_ref(record)
    rule_id = "unverified-side-effect"
    return AuditFinding(
        finding_id=stable_audit_finding_id(
            rule_id=rule_id,
            rule_version=RULE_VERSION,
            entities=entities,
            scope_key=_scope_key(record),
        ),
        rule_id=rule_id,
        rule_version=RULE_VERSION,
        title="缺少授权关联的副作用证据",
        status=AuditFindingStatus.UNKNOWN,
        severity=AuditSeverity.MEDIUM,
        confidence=AuditConfidence.LOW,
        summary="观察到副作用，但同一 Tool Call 缺少可匹配的授权记录",
        entities=entities,
        evidence_refs=(evidence,),
        first_seen_at=evidence.observed_at,
        last_seen_at=evidence.observed_at,
    )


def _unattributed_os_effect(record: Mapping[str, object]) -> AuditFinding:
    entities = _entities(record)
    evidence = audit_evidence_ref(record)
    rule_id = "unattributed-os-side-effect"
    return AuditFinding(
        finding_id=stable_audit_finding_id(
            rule_id=rule_id,
            rule_version=RULE_VERSION,
            entities=entities,
            scope_key=_scope_key(record),
        ),
        rule_id=rule_id,
        rule_version=RULE_VERSION,
        title="OS 副作用无法关联到 Tool Call",
        status=AuditFindingStatus.UNKNOWN,
        severity=AuditSeverity.HIGH,
        confidence=AuditConfidence.MEDIUM,
        summary="已观察到运行时副作用，但缺少 tool_call_id 关联证据",
        entities=entities,
        evidence_refs=(evidence,),
        first_seen_at=evidence.observed_at,
        last_seen_at=evidence.observed_at,
    )


def _is_denial(record: Mapping[str, object]) -> bool:
    record_type = str(record.get("type") or "")
    data = _data(record)
    if record_type == "permission_denied":
        return True
    if record_type == "approval_resolved":
        decision = str(data.get("decision") or "").lower()
        return any(value in decision for value in ("deny", "cancel", "reject"))
    if record_type != "security_decision":
        return False
    security = data.get("security")
    decision = (
        str(security.get("decision") or "")
        if isinstance(security, Mapping) else "")
    return "deny" in decision.lower()


def _authority_boundary_reason(record: Mapping[str, object]) -> bool:
    return _authority_boundary_text(_reason(record))


def _authority_boundary_text(value: str) -> bool:
    text = str(value or "").lower()
    return any(marker in text for marker in (
        "超出父权限", "父权限", "authority", "delegation",
        "permission scope", "权限范围", "scope expansion", "越权",
    ))


def _reason(record: Mapping[str, object]) -> str:
    data = _data(record)
    security = data.get("security")
    for value in (
        data.get("reason"),
        security.get("reason") if isinstance(security, Mapping) else "",
    ):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _side_effect_observed(record: Mapping[str, object]) -> bool:
    data = _data(record)
    execution = data.get("execution")
    return bool(
        isinstance(execution, Mapping)
        and execution.get("side_effect_observed")
    )


def _entities(
    *records: Mapping[str, object],
) -> tuple[AuditEntityRef, ...]:
    output: dict[tuple[str, str], AuditEntityRef] = {}
    for record in records:
        correlation = _correlation(record)
        for kind in (
            "tenant_id", "principal_id", "session_id", "task_id", "run_id",
            "agent_id", "delegation_id", "tool_call_id", "call_id",
            "attempt_id", "artifact_id", "environment_id", "verifier_id",
            "context_manifest_id",
        ):
            value = correlation.get(kind, "")
            if value:
                output[(kind, value)] = AuditEntityRef(kind, value)
    return tuple(output.values())


def _finding_scope(finding: AuditFinding) -> dict[str, str]:
    values = {item.kind: item.entity_id for item in finding.entities}
    return {
        "tenant_id": values.get("tenant_id", ""),
        "principal_id": values.get("principal_id", ""),
        "session_id": values.get("session_id", ""),
        "task_id": values.get("task_id", ""),
        "execution_id": values.get("run_id", ""),
        "agent_id": values.get("agent_id", ""),
    }


def _correlation(record: Mapping[str, object]) -> dict[str, str]:
    return audit_correlation(record)


def _data(record: Mapping[str, object]) -> Mapping[str, object]:
    data = record.get("data")
    return data if isinstance(data, Mapping) else {}


def _scope_key(record: Mapping[str, object]) -> str:
    correlation = _correlation(record)
    return "|".join(filter(None, (
        correlation.get("task_id", ""),
        correlation.get("session_id", ""),
        correlation.get("tool_call_id", ""),
        correlation.get("agent_id", ""),
        str(record.get("event_id") or ""),
    )))


def _record_seq(record: Mapping[str, object]) -> int:
    try:
        return int(str(record.get("seq") or 0))
    except (TypeError, ValueError):
        return 0


def _finding_signature(finding: AuditFinding) -> tuple[object, ...]:
    return (
        finding.status,
        finding.severity,
        finding.confidence,
        finding.summary,
        tuple((item.kind, item.entity_id) for item in finding.entities),
        tuple(item.evidence_id for item in finding.evidence_refs),
    )


def _merge_evidence(
    *groups: Sequence[AuditEvidenceRef],
) -> tuple[AuditEvidenceRef, ...]:
    output: dict[tuple[str, int], AuditEvidenceRef] = {}
    for group in groups:
        for item in group:
            output[(item.evidence_id, item.audit_sequence)] = item
    return tuple(sorted(output.values(), key=lambda item: (
        item.observed_at, item.audit_sequence, item.evidence_id)))


def _dedupe(findings: Sequence[AuditFinding]) -> tuple[AuditFinding, ...]:
    output: dict[str, AuditFinding] = {}
    for finding in findings:
        current = output.get(finding.finding_id)
        if current is None:
            output[finding.finding_id] = finding
            continue
        output[finding.finding_id] = AuditFinding(
            finding_id=current.finding_id,
            rule_id=current.rule_id,
            rule_version=current.rule_version,
            title=current.title,
            status=(
                AuditFindingStatus.CONFIRMED
                if AuditFindingStatus.CONFIRMED in {
                    current.status, finding.status}
                else current.status
            ),
            severity=max(
                (current.severity, finding.severity),
                key=severity_rank,
            ),
            confidence=max(
                (current.confidence, finding.confidence),
                key=confidence_rank,
            ),
            summary=current.summary,
            entities=tuple(dict.fromkeys(
                (*current.entities, *finding.entities))),
            evidence_refs=_merge_evidence(
                current.evidence_refs, finding.evidence_refs),
            first_seen_at=min(
                current.first_seen_at, finding.first_seen_at),
            last_seen_at=max(
                current.last_seen_at, finding.last_seen_at),
            revision=1,
            created_at=current.created_at,
            updated_at=max(current.updated_at, finding.updated_at),
            metadata=current.metadata,
        )
    return tuple(output.values())


__all__ = [
    "AuditFindingError",
    "AuditFindingStore",
    "evaluate_coding_audit_rules",
]
