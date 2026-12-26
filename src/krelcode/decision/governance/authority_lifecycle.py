"""In-memory reference stores for outcome, session, evidence and workflow."""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from dataclasses import replace
from typing import Mapping

from krelcode.contracts.evidence_lifecycle import (
    EvidenceLifecycleError,
    EvidenceLifecycleRecord,
    EvidenceLifecycleStatus,
    EvidenceLifecycleStorePort,
)
from krelcode.contracts.acceptance import AcceptanceEvidence, AcceptanceResult
from krelcode.contracts.outcome import BusinessOutcome, OutcomeStatus
from krelcode.contracts.outcome_authority import (
    OutcomeAuthorityAuditEvent,
    OutcomeAuthorityConflict,
    OutcomeAuthorityConsumption,
    OutcomeAuthorityDecision,
    OutcomeAuthorityGrant,
    OutcomeAuthorityStatus,
    outcome_decision_digest,
)
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.contracts.task_session_binding import (
    TaskSessionBinding,
    TaskSessionBindingDecision,
    TaskSessionBindingStatus,
)
from krelcode.contracts.workflow_checkpoint import (
    WorkflowNodeCheckpointBinding,
)


class InMemoryOutcomeAuthorityStore:
    """Atomic single-use grants with append-only content-light audit."""

    def __init__(self) -> None:
        self._grants: dict[str, OutcomeAuthorityGrant] = {}
        self._consumptions: dict[str, OutcomeAuthorityConsumption] = {}
        self._outcome_consumption: dict[str, str] = {}
        self._uses: dict[str, int] = {}
        self._audit: list[OutcomeAuthorityAuditEvent] = []
        self._lock = threading.RLock()

    def put(self, grant: OutcomeAuthorityGrant) -> OutcomeAuthorityGrant:
        with self._lock:
            existing = self._grants.get(grant.grant_id)
            if existing is not None:
                if existing != grant:
                    raise OutcomeAuthorityConflict(
                        f"Outcome grant 已存在且内容不同: {grant.grant_id}")
                return existing
            self._grants[grant.grant_id] = grant
            self._append_audit(
                "grant_issued", grant, outcome_id="", actor_id=grant.issuer_id)
            return grant

    def get(self, grant_id: str) -> OutcomeAuthorityGrant | None:
        with self._lock:
            return self._grants.get(str(grant_id))

    def revoke(
        self,
        grant_id: str,
        *,
        actor_id: str,
        reason: str,
        revoked_at: float | None = None,
    ) -> OutcomeAuthorityGrant:
        with self._lock:
            grant = self._grants.get(str(grant_id))
            if grant is None:
                raise KeyError(grant_id)
            updated = replace(
                grant,
                revoked_at=(
                    time.time() if revoked_at is None else float(revoked_at)
                ),
                metadata={
                    **dict(grant.metadata),
                    "revoked_by": str(actor_id),
                    "revocation_reason": str(reason),
                },
            )
            self._grants[updated.grant_id] = updated
            self._append_audit(
                "grant_revoked",
                updated,
                outcome_id="",
                actor_id=str(actor_id),
                reason=str(reason),
            )
            return updated

    def consume(
        self,
        grant_id: str,
        outcome: BusinessOutcome,
        *,
        actor_id: str,
    ) -> OutcomeAuthorityDecision:
        digest = outcome_decision_digest(outcome)
        with self._lock:
            existing_id = self._outcome_consumption.get(outcome.outcome_id)
            if existing_id is not None:
                existing = self._consumptions[existing_id]
                allowed = existing.decision_digest == digest
                return OutcomeAuthorityDecision(
                    allowed=allowed,
                    reasons=() if allowed else (
                        "同一 Outcome 的决策摘要发生变化",
                    ),
                    grant=self._grants.get(existing.grant_id),
                    consumption=existing,
                )
            grant = self._grants.get(str(grant_id))
            if grant is None:
                return OutcomeAuthorityDecision(
                    allowed=False,
                    reasons=("Outcome Authority Grant 不存在",),
                )
            reasons: list[str] = []
            status = grant.status(
                uses=self._uses.get(grant.grant_id, 0))
            if status is not OutcomeAuthorityStatus.ACTIVE:
                reasons.append(f"Outcome grant status={status.value}")
            if grant.task_id != outcome.task_id:
                reasons.append("Outcome grant task scope 不匹配")
            if grant.tenant_id != (outcome.tenant_id or "local"):
                reasons.append("Outcome grant tenant scope 不匹配")
            if OutcomeStatus(outcome.status) not in set(
                grant.allowed_statuses
            ):
                reasons.append("Outcome status 不在 grant 允许范围")
            if (
                grant.allowed_use_contexts
                and outcome.use_context not in grant.allowed_use_contexts
            ):
                reasons.append(
                    "Outcome use_context 不在 grant 允许范围")
            if (
                grant.allowed_verifier_ids
                and outcome.verifier_id not in grant.allowed_verifier_ids
            ):
                reasons.append(
                    "Outcome verifier 不在 grant 允许范围")
            if grant.allowed_evidence_sources and not any(
                ref.partition(":")[0] in grant.allowed_evidence_sources
                for ref in outcome.evidence_refs
            ):
                reasons.append(
                    "Outcome evidence source 不在 grant 允许范围")
            if str(actor_id) != grant.subject_id:
                reasons.append("Outcome 决策主体与 grant subject 不匹配")
            if (
                outcome.authority_subject_id
                and outcome.authority_subject_id != grant.subject_id
            ):
                reasons.append("Outcome authority_subject_id 与 grant 不匹配")
            if reasons:
                self._append_audit(
                    "decision_denied",
                    grant,
                    outcome_id=outcome.outcome_id,
                    actor_id=str(actor_id),
                    reason="; ".join(reasons),
                    metadata={"decision_digest": digest},
                )
                return OutcomeAuthorityDecision(
                    allowed=False,
                    reasons=tuple(reasons),
                    grant=grant,
                )
            consumption = OutcomeAuthorityConsumption(
                consumption_id=f"outcome-consumption-{uuid.uuid4().hex[:16]}",
                grant_id=grant.grant_id,
                outcome_id=outcome.outcome_id,
                task_id=outcome.task_id,
                decision_digest=digest,
            )
            self._consumptions[consumption.consumption_id] = consumption
            self._outcome_consumption[outcome.outcome_id] = (
                consumption.consumption_id)
            self._uses[grant.grant_id] = (
                self._uses.get(grant.grant_id, 0) + 1)
            self._append_audit(
                "decision_consumed",
                grant,
                outcome_id=outcome.outcome_id,
                actor_id=str(actor_id),
                metadata={
                    "decision_digest": digest,
                    "consumption_id": consumption.consumption_id,
                },
            )
            return OutcomeAuthorityDecision(
                allowed=True,
                grant=grant,
                consumption=consumption,
            )

    def audit_events(self) -> tuple[OutcomeAuthorityAuditEvent, ...]:
        with self._lock:
            return tuple(self._audit)

    def _append_audit(
        self,
        action: str,
        grant: OutcomeAuthorityGrant,
        *,
        outcome_id: str,
        actor_id: str,
        reason: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        self._audit.append(OutcomeAuthorityAuditEvent(
            event_id=f"outcome-audit-{uuid.uuid4().hex[:16]}",
            action=action,
            grant_id=grant.grant_id,
            outcome_id=outcome_id,
            actor_id=actor_id,
            task_id=grant.task_id,
            reason=reason,
            metadata=metadata or {},
        ))


class InMemoryTaskSessionBindingStore:
    def __init__(self) -> None:
        self._bindings: dict[str, TaskSessionBinding] = {}
        self._task_binding: dict[str, str] = {}
        self._lock = threading.RLock()

    def bind(self, binding: TaskSessionBinding) -> TaskSessionBinding:
        if not binding.authority_verified:
            raise ValueError(
                "TaskSessionBinding.authority_verified 必须为 true")
        with self._lock:
            existing = self._bindings.get(binding.binding_id)
            if existing is not None:
                if existing != binding:
                    raise ValueError("TaskSessionBinding 内容冲突")
                return existing
            active_id = self._task_binding.get(binding.task_id)
            active = self._bindings.get(active_id or "")
            if (
                active is not None
                and active.status() is TaskSessionBindingStatus.ACTIVE
            ):
                raise ValueError("Task 已有 active Session binding")
            self._bindings[binding.binding_id] = binding
            self._task_binding[binding.task_id] = binding.binding_id
            return binding

    def get(self, binding_id: str) -> TaskSessionBinding | None:
        with self._lock:
            return self._bindings.get(str(binding_id))

    def for_task(self, task_id: str) -> TaskSessionBinding | None:
        with self._lock:
            binding_id = self._task_binding.get(str(task_id))
            return self._bindings.get(binding_id or "")

    def revoke(
        self,
        binding_id: str,
        *,
        actor_id: str,
        reason: str,
        revoked_at: float | None = None,
    ) -> TaskSessionBinding:
        with self._lock:
            binding = self._bindings.get(str(binding_id))
            if binding is None:
                raise KeyError(binding_id)
            updated = replace(
                binding,
                revoked_at=(
                    time.time() if revoked_at is None else float(revoked_at)
                ),
                metadata={
                    **dict(binding.metadata),
                    "revoked_by": str(actor_id),
                    "revocation_reason": str(reason),
                },
            )
            self._bindings[updated.binding_id] = updated
            return updated

    def verify(
        self,
        *,
        binding_id: str,
        task_id: str,
        session_id: str,
        tenant_id: str,
        principal_id: str,
        task_state_digest: str = "",
        checkpoint_id: str = "",
        workspace_id: str = "",
        environment_id: str = "",
        now: float | None = None,
    ) -> TaskSessionBindingDecision:
        with self._lock:
            binding = self._bindings.get(str(binding_id))
            if binding is None:
                return TaskSessionBindingDecision(
                    allowed=False, reasons=("binding 不存在",))
            reasons: list[str] = []
            status = binding.status(now=now)
            if status is not TaskSessionBindingStatus.ACTIVE:
                reasons.append(f"binding status={status.value}")
            for name, actual, expected in (
                ("task", task_id, binding.task_id),
                ("session", session_id, binding.session_id),
                ("tenant", tenant_id or "local", binding.tenant_id),
                ("principal", principal_id, binding.principal_id),
            ):
                if str(actual) != expected:
                    reasons.append(f"{name} scope 不匹配")
            if (
                binding.task_state_digest
                and task_state_digest
                and binding.task_state_digest != task_state_digest
            ):
                reasons.append("task state digest 不匹配")
            if (
                binding.checkpoint_id
                and checkpoint_id
                and binding.checkpoint_id != checkpoint_id
            ):
                reasons.append("checkpoint 不匹配")
            if (
                binding.allowed_workspace_ids
                and workspace_id not in binding.allowed_workspace_ids
            ):
                reasons.append("workspace 不在 binding scope")
            if (
                binding.allowed_environment_ids
                and environment_id not in binding.allowed_environment_ids
            ):
                reasons.append("environment 不在 binding scope")
            return TaskSessionBindingDecision(
                allowed=not reasons,
                reasons=tuple(reasons),
                binding=binding,
            )


class InMemoryEvidenceLifecycleStore:
    def __init__(self) -> None:
        self._records: dict[str, EvidenceLifecycleRecord] = {}
        self._lock = threading.RLock()

    def add_candidate(
        self,
        record: EvidenceLifecycleRecord,
    ) -> EvidenceLifecycleRecord:
        with self._lock:
            if record.status is not EvidenceLifecycleStatus.CANDIDATE:
                raise EvidenceLifecycleError(
                    "新 Evidence 必须是 candidate")
            existing = self._records.get(record.evidence_id)
            if existing is not None:
                if existing.to_dict() != record.to_dict():
                    raise EvidenceLifecycleError("Evidence ID 内容冲突")
                return existing
            self._records[record.evidence_id] = record
            return record

    def select(
        self,
        evidence_id: str,
        check_id: str,
    ) -> EvidenceLifecycleRecord:
        with self._lock:
            record = self._require(evidence_id)
            if EvidenceLifecycleStatus(record.status) not in {
                EvidenceLifecycleStatus.CANDIDATE,
                EvidenceLifecycleStatus.SELECTED,
            }:
                raise EvidenceLifecycleError(
                    "Evidence 当前状态不能选择: "
                    f"{EvidenceLifecycleStatus(record.status).value}")
            updated = replace(
                record,
                status=EvidenceLifecycleStatus.SELECTED,
                selected_by_checks=tuple(dict.fromkeys(
                    (*record.selected_by_checks, str(check_id).strip()))),
            )
            self._records[evidence_id] = updated
            return updated

    def accept(
        self,
        evidence_id: str,
        check_id: str = "",
    ) -> EvidenceLifecycleRecord:
        with self._lock:
            record = self._require(evidence_id)
            if EvidenceLifecycleStatus(record.status) not in {
                EvidenceLifecycleStatus.SELECTED,
                EvidenceLifecycleStatus.ACCEPTED,
            }:
                raise EvidenceLifecycleError(
                    "Evidence 必须先被 check 选择")
            checks = tuple(dict.fromkeys(
                (*record.selected_by_checks, str(check_id).strip())))
            if not any(checks):
                raise EvidenceLifecycleError(
                    "accepted Evidence 必须关联至少一个 check")
            updated = replace(
                record,
                status=EvidenceLifecycleStatus.ACCEPTED,
                selected_by_checks=checks,
            )
            self._records[evidence_id] = updated
            return updated

    def reject(
        self,
        evidence_id: str,
        reason: str,
    ) -> EvidenceLifecycleRecord:
        with self._lock:
            record = self._require(evidence_id)
            if EvidenceLifecycleStatus(record.status) is (
                EvidenceLifecycleStatus.STALE
            ):
                raise EvidenceLifecycleError("stale Evidence 不能重新拒绝")
            updated = replace(
                record,
                status=EvidenceLifecycleStatus.REJECTED,
                rejected_reason=str(reason),
            )
            self._records[evidence_id] = updated
            return updated

    def mark_stale(
        self,
        evidence_id: str,
        *,
        superseded_by: str = "",
    ) -> EvidenceLifecycleRecord:
        with self._lock:
            record = self._require(evidence_id)
            updated = replace(
                record,
                status=EvidenceLifecycleStatus.STALE,
                superseded_by=str(superseded_by),
            )
            self._records[evidence_id] = updated
            return updated

    def get(self, evidence_id: str) -> EvidenceLifecycleRecord | None:
        with self._lock:
            return self._records.get(str(evidence_id))

    def list_for_task(
        self,
        task_id: str,
        *,
        statuses: tuple[EvidenceLifecycleStatus | str, ...] = (),
    ) -> tuple[EvidenceLifecycleRecord, ...]:
        selected = {
            EvidenceLifecycleStatus(item) for item in statuses
        }
        with self._lock:
            return tuple(
                item for item in self._records.values()
                if item.task_id == task_id
                and (
                    not selected
                    or EvidenceLifecycleStatus(item.status) in selected
                )
            )

    def _require(self, evidence_id: str) -> EvidenceLifecycleRecord:
        record = self._records.get(str(evidence_id))
        if record is None:
            raise EvidenceLifecycleError(
                f"Evidence 不存在: {evidence_id}")
        return record


class InMemoryWorkflowCheckpointBindingStore:
    def __init__(self) -> None:
        self._bindings: dict[str, WorkflowNodeCheckpointBinding] = {}
        self._node_binding: dict[tuple[str, str, str], str] = {}
        self._lock = threading.RLock()

    def bind(
        self,
        binding: WorkflowNodeCheckpointBinding,
        checkpoint: RuntimeCheckpointRef,
    ) -> WorkflowNodeCheckpointBinding:
        runtime_task_id = binding.runtime_task_id or binding.task_id
        if checkpoint.task_id and checkpoint.task_id != runtime_task_id:
            raise ValueError("Checkpoint task 与 Workflow binding 不匹配")
        if checkpoint.checkpoint_id != binding.checkpoint_id:
            raise ValueError("Checkpoint ID 与 Workflow binding 不匹配")
        with self._lock:
            key = (
                binding.task_id,
                binding.plan_revision_id,
                binding.node_id,
            )
            existing_id = self._node_binding.get(key)
            if existing_id is not None:
                existing = self._bindings[existing_id]
                if existing != binding:
                    raise ValueError(
                        "Workflow node 已绑定到其他 checkpoint")
                return existing
            self._bindings[binding.binding_id] = binding
            self._node_binding[key] = binding.binding_id
            return binding

    def get(self, binding_id: str) -> WorkflowNodeCheckpointBinding | None:
        with self._lock:
            return self._bindings.get(str(binding_id))

    def for_node(
        self,
        task_id: str,
        node_id: str,
        plan_revision_id: str = "",
    ) -> WorkflowNodeCheckpointBinding | None:
        with self._lock:
            if plan_revision_id:
                binding_id = self._node_binding.get((
                    str(task_id), str(plan_revision_id), str(node_id)))
                return self._bindings.get(binding_id or "")
            for binding in sorted(
                self._bindings.values(),
                key=lambda item: item.created_at,
                reverse=True,
            ):
                if (
                    binding.task_id == str(task_id)
                    and binding.node_id == str(node_id)
                ):
                    return binding
            return None


def ingest_acceptance_evidence(
    store: EvidenceLifecycleStorePort,
    *,
    task_id: str,
    result: AcceptanceResult,
) -> tuple[EvidenceLifecycleRecord, ...]:
    """Project one AcceptanceResult into candidate/selected/accepted state."""

    evidence_ids: dict[tuple[str, str, str], str] = {}
    records: list[EvidenceLifecycleRecord] = []
    for index, evidence in enumerate(result.evidence):
        evidence_id = _acceptance_evidence_id(
            task_id, evidence, index)
        key = (evidence.kind, evidence.source, evidence.digest)
        evidence_ids[key] = evidence_id
        record = store.add_candidate(EvidenceLifecycleRecord(
            evidence_id=evidence_id,
            task_id=task_id,
            kind=evidence.kind,
            source=evidence.source,
            digest=evidence.digest,
            scope=evidence.scope,
            observed_at=evidence.observed_at,
            metadata={
                "fresh": evidence.fresh,
                "freshness_reason": evidence.freshness_reason,
                "passed": evidence.passed,
            },
        ))
        records.append(record)
    for check in result.checks:
        for evidence in check.evidence:
            selected_id = evidence_ids.get(
                (evidence.kind, evidence.source, evidence.digest))
            if selected_id is not None:
                store.select(selected_id, check.criterion)
    completed: list[EvidenceLifecycleRecord] = []
    for record in records:
        selected = store.get(record.evidence_id)
        if selected is None:
            continue
        if selected.status is EvidenceLifecycleStatus.CANDIDATE:
            completed.append(selected)
        elif result.passed and bool(
            selected.metadata.get("passed", False)
        ):
            completed.append(store.accept(
                selected.evidence_id,
                selected.selected_by_checks[0],
            ))
        elif (
            not result.passed
            and not bool(selected.metadata.get("passed", False))
        ):
            completed.append(store.reject(
                selected.evidence_id,
                result.reason or "acceptance failed",
            ))
        else:
            completed.append(selected)
    return tuple(completed)


def _acceptance_evidence_id(
    task_id: str,
    evidence: AcceptanceEvidence,
    index: int,
) -> str:
    identity = evidence.digest or (
        f"{evidence.kind}:{evidence.source}:{evidence.sequence}:{index}")
    return "evidence-" + hashlib.sha256(
        f"{task_id}:{identity}".encode("utf-8")
    ).hexdigest()[:24]


__all__ = [
    "InMemoryEvidenceLifecycleStore",
    "InMemoryOutcomeAuthorityStore",
    "InMemoryTaskSessionBindingStore",
    "InMemoryWorkflowCheckpointBindingStore",
    "ingest_acceptance_evidence",
]
