"""Outcome authority, Task Session binding, evidence and workflow bindings."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from krelcode.contracts.evidence_lifecycle import (
    EvidenceLifecycleError,
    EvidenceLifecycleRecord,
    EvidenceLifecycleStatus,
)
from krelcode.contracts.acceptance import (
    AcceptanceCheck,
    AcceptanceEvidence,
    AcceptanceResult,
    AcceptanceStatus,
)
from krelcode.contracts.application import AcceptanceContract
from krelcode.contracts.outcome import (
    BusinessOutcome,
    OutcomeAdmissionStatus,
    OutcomeSource,
    OutcomeStatus,
    OutcomeUseContext,
)
from krelcode.contracts.outcome_authority import (
    OutcomeAuthorityDenied,
    OutcomeAuthorityGrant,
)
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.contracts.task_session_binding import TaskSessionBinding
from krelcode.contracts.workflow_checkpoint import (
    bind_plan_node_checkpoint,
)
from krelcode.contracts.plan import PlanNode, PlanNodeStatus
from krelcode.governance.authority_lifecycle import (
    InMemoryEvidenceLifecycleStore,
    InMemoryOutcomeAuthorityStore,
    InMemoryTaskSessionBindingStore,
    InMemoryWorkflowCheckpointBindingStore,
    ingest_acceptance_evidence,
)
from krelcode.observability.outcomes import OutcomeEvaluator, OutcomeStore


def _manual_outcome(
    *,
    outcome_id: str = "outcome-a",
    task_id: str = "task-a",
    status: OutcomeStatus = OutcomeStatus.SUCCESS,
    authority_ref: str = "outcome-grant-a",
) -> BusinessOutcome:
    return BusinessOutcome(
        outcome_id=outcome_id,
        trace_id="trace-a",
        task_id=task_id,
        status=status,
        source=OutcomeSource.MANUAL,
        tenant_id="tenant-a",
        authority_ref=authority_ref,
        authority_subject_id="reviewer-a",
        acceptance_result_digest="acceptance-digest",
        evidence_refs=("evidence-a", "evidence-b"),
        verifier_id="reviewer-a",
    )


def _grant(
    *,
    grant_id: str = "outcome-grant-a",
    allowed: tuple[OutcomeStatus, ...] = (OutcomeStatus.SUCCESS,),
) -> OutcomeAuthorityGrant:
    return OutcomeAuthorityGrant(
        grant_id=grant_id,
        task_id="task-a",
        tenant_id="tenant-a",
        issuer_id="owner-a",
        subject_id="reviewer-a",
        allowed_statuses=allowed,
        expires_at=time.time() + 300,
    )


def test_manual_outcome_requires_and_consumes_authority_grant(
    tmp_path: Path,
) -> None:
    authority = InMemoryOutcomeAuthorityStore()
    authority.put(_grant())
    store = OutcomeStore(tmp_path, authority_store=authority)
    outcome = _manual_outcome()

    recorded = store.record(outcome)

    assert recorded.authority_decision_id.startswith(
        "outcome-consumption-")
    assert store.list()[0].authority_decision_id == (
        recorded.authority_decision_id)
    assert [item.action for item in authority.audit_events()] == [
        "grant_issued", "decision_consumed"]

    replay = store.record(outcome)
    assert replay.authority_decision_id == recorded.authority_decision_id

    with pytest.raises(OutcomeAuthorityDenied):
        store.record(_manual_outcome(outcome_id="outcome-b"))


def test_revoked_outcome_grant_fails_closed(tmp_path: Path) -> None:
    authority = InMemoryOutcomeAuthorityStore()
    authority.put(_grant())
    authority.revoke(
        "outcome-grant-a",
        actor_id="security-admin",
        reason="review access withdrawn",
    )
    store = OutcomeStore(tmp_path, authority_store=authority)

    with pytest.raises(OutcomeAuthorityDenied):
        store.record(_manual_outcome())
    actions = [item.action for item in authority.audit_events()]
    assert actions[-1] == "decision_denied"


def test_manual_outcome_without_authority_ref_is_rejected(
    tmp_path: Path,
) -> None:
    store = OutcomeStore(
        tmp_path,
        authority_store=InMemoryOutcomeAuthorityStore(),
    )
    outcome = BusinessOutcome(
        trace_id="trace-a",
        task_id="task-a",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.MANUAL,
        tenant_id="tenant-a",
        authority_subject_id="reviewer-a",
    )

    with pytest.raises(OutcomeAuthorityDenied, match="authority_ref"):
        store.record(outcome)


def test_manual_outcome_fails_closed_without_authority_store(
    tmp_path: Path,
) -> None:
    store = OutcomeStore(tmp_path)

    with pytest.raises(OutcomeAuthorityDenied, match="authority store"):
        store.record(_manual_outcome())


def test_acceptance_outcomes_require_authority_for_every_source(
    tmp_path: Path,
) -> None:
    authority = InMemoryOutcomeAuthorityStore()
    authority.put(_grant())
    store = OutcomeStore(
        tmp_path,
        authority_store=authority,
        trusted_verifier_ids=("ci-verifier",),
    )
    accepted_input = BusinessOutcome(
        outcome_id="outcome-ci",
        trace_id="trace-ci",
        task_id="task-a",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.CI,
        tenant_id="tenant-a",
        use_context=OutcomeUseContext.COST_ACCEPTANCE,
        verifier_id="ci-verifier",
        authority_ref="outcome-grant-a",
        authority_subject_id="reviewer-a",
        acceptance_result_digest="acceptance-digest",
        evidence_refs=("ci:run-1",),
    )
    accepted = store.record(accepted_input)
    assert accepted.admission_status is OutcomeAdmissionStatus.ACCEPTED
    assert accepted.accepted_for_use is True

    diagnostic = store.record(BusinessOutcome(
        outcome_id="outcome-diagnostic",
        trace_id="trace-diagnostic",
        task_id="task-a",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.TICKET,
        tenant_id="tenant-a",
    ))
    assert diagnostic.admission_status is OutcomeAdmissionStatus.CANDIDATE
    assert store.list(accepted_only=True) == (accepted,)

    report = OutcomeEvaluator().evaluate(
        (accepted, diagnostic), {}, admitted_only=True)
    assert report.total == 1
    assert report.admitted_total == 1
    assert report.candidate_total == 1
    assert report.provenance is not None

    with pytest.raises(OutcomeAuthorityDenied, match="authority_ref"):
        store.record(BusinessOutcome(
            outcome_id="outcome-untrusted",
            trace_id="trace-untrusted",
            task_id="task-a",
            status=OutcomeStatus.SUCCESS,
            source=OutcomeSource.CI,
            tenant_id="tenant-a",
            use_context=OutcomeUseContext.RELEASE_GATE,
            verifier_id="ci-verifier",
            acceptance_result_digest="acceptance-digest",
            evidence_refs=("ci:run-2",),
        ))


def test_outcome_grant_can_narrow_use_verifier_and_evidence_source(
    tmp_path: Path,
) -> None:
    authority = InMemoryOutcomeAuthorityStore()
    authority.put(OutcomeAuthorityGrant(
        grant_id="narrow-outcome-grant",
        task_id="task-a",
        tenant_id="tenant-a",
        issuer_id="owner-a",
        subject_id="reviewer-a",
        allowed_statuses=(OutcomeStatus.SUCCESS,),
        allowed_use_contexts=(OutcomeUseContext.RELEASE_GATE,),
        allowed_verifier_ids=("ci-verifier",),
        allowed_evidence_sources=("ci",),
    ))
    store = OutcomeStore(tmp_path, authority_store=authority)
    with pytest.raises(OutcomeAuthorityDenied, match="use_context"):
        store.record(BusinessOutcome(
            outcome_id="outcome-wrong-context",
            trace_id="trace-context",
            task_id="task-a",
            status=OutcomeStatus.SUCCESS,
            source=OutcomeSource.CI,
            tenant_id="tenant-a",
            use_context=OutcomeUseContext.COST_ACCEPTANCE,
            verifier_id="ci-verifier",
            authority_ref="narrow-outcome-grant",
            authority_subject_id="reviewer-a",
            acceptance_result_digest="acceptance-digest",
            evidence_refs=("ci:run-1",),
        ))


def test_task_session_binding_enforces_scope_and_revocation() -> None:
    store = InMemoryTaskSessionBindingStore()
    binding = TaskSessionBinding(
        binding_id="binding-a",
        task_id="task-a",
        session_id="session-b",
        tenant_id="tenant-a",
        principal_id="principal-a",
        authority_ref="task-session-grant",
        authority_verified=True,
        checkpoint_id="checkpoint-a",
        allowed_workspace_ids=("workspace-a",),
    )
    store.bind(binding)

    allowed = store.verify(
        binding_id="binding-a",
        task_id="task-a",
        session_id="session-b",
        tenant_id="tenant-a",
        principal_id="principal-a",
        checkpoint_id="checkpoint-a",
        workspace_id="workspace-a",
    )
    rejected = store.verify(
        binding_id="binding-a",
        task_id="task-a",
        session_id="session-c",
        tenant_id="tenant-a",
        principal_id="principal-a",
        checkpoint_id="checkpoint-a",
        workspace_id="workspace-a",
    )

    assert allowed.allowed
    assert not rejected.allowed
    store.revoke(
        "binding-a",
        actor_id="owner-a",
        reason="session owner changed",
    )
    assert not store.verify(
        binding_id="binding-a",
        task_id="task-a",
        session_id="session-b",
        tenant_id="tenant-a",
        principal_id="principal-a",
        checkpoint_id="checkpoint-a",
        workspace_id="workspace-a",
    ).allowed


def test_evidence_candidate_selected_accepted_and_stale() -> None:
    store = InMemoryEvidenceLifecycleStore()
    candidate = store.add_candidate(EvidenceLifecycleRecord(
        evidence_id="evidence-a",
        task_id="task-a",
        kind="test-result",
        source="pytest",
        digest="sha256:a",
    ))
    selected = store.select("evidence-a", "tests-pass")
    accepted = store.accept("evidence-a", "tests-pass")
    stale = store.mark_stale(
        "evidence-a", superseded_by="evidence-b")

    assert candidate.status is EvidenceLifecycleStatus.CANDIDATE
    assert selected.status is EvidenceLifecycleStatus.SELECTED
    assert accepted.status is EvidenceLifecycleStatus.ACCEPTED
    assert stale.status is EvidenceLifecycleStatus.STALE
    with pytest.raises(EvidenceLifecycleError):
        store.accept("evidence-a", "tests-pass")


def test_acceptance_result_populates_evidence_lifecycle() -> None:
    evidence = AcceptanceEvidence(
        kind="test-result",
        source="pytest",
        passed=True,
        digest="sha256:test",
        fresh=True,
    )
    result = AcceptanceResult(
        status=AcceptanceStatus.PASSED,
        request_goal="fix",
        contract=AcceptanceContract(),
        evidence=(evidence,),
        checks=(AcceptanceCheck(
            criterion="tests-pass",
            passed=True,
            evidence=(evidence,),
        ),),
    )
    store = InMemoryEvidenceLifecycleStore()

    ingested = ingest_acceptance_evidence(
        store,
        task_id="task-a",
        result=result,
    )

    assert ingested[0].status is EvidenceLifecycleStatus.ACCEPTED
    assert ingested[0].selected_by_checks == ("tests-pass",)


def test_workflow_node_binding_validates_checkpoint_identity() -> None:
    store = InMemoryWorkflowCheckpointBindingStore()
    checkpoint = RuntimeCheckpointRef(
        checkpoint_id="checkpoint-node-a",
        kind="workflow_node",
        task_id="task-a",
        digest="state-digest",
    )
    node = PlanNode(
        id="node-a",
        objective="node objective",
        status=PlanNodeStatus.COMPLETED,
        evidence_refs=("artifact-a",),
    )
    binding = bind_plan_node_checkpoint(
        task_id="task-a",
        plan_id="plan-a",
        plan_revision_id="revision-a",
        node=node,
        checkpoint=checkpoint,
        inputs={"input-a": "value"},
        outputs={"artifact-a": "digest"},
    )

    bound = store.bind(binding, checkpoint)

    assert bound == binding
    assert store.for_node("task-a", "node-a") == binding
    with pytest.raises(ValueError):
        store.bind(
            bind_plan_node_checkpoint(
                task_id="task-a",
                plan_id="plan-a",
                plan_revision_id="revision-a",
                node=node,
                checkpoint=RuntimeCheckpointRef(
                    checkpoint_id="other-checkpoint",
                    kind="workflow_node",
                    task_id="task-a",
                ),
                inputs={"input-b": "other"},
                outputs={"artifact-b": "digest"},
            ),
            checkpoint,
        )
