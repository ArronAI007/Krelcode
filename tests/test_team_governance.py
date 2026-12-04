"""Team authority snapshots, trace links, metrics and trace governance."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.credentials import CredentialGrant
from krelcode.contracts.environment_models import SecretReference
from krelcode.contracts.governance import AuditCorrelation
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.observability_metrics import (
    HIGH_CARDINALITY_LABELS,
    MetricObservation,
)
from krelcode.contracts.principal import (
    PrincipalVerificationSource,
    VerifiedPrincipal,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import (
    TeamManifest,
    TeamMember,
    TeamWorkItem,
    TeamWorkItemStatus,
    WorkItemBlocker,
)
from krelcode.contracts.team_governance import (
    SubjectKind,
    SubjectRef,
    TeamObservabilityPolicy,
    TeamSpanLink,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)
from krelcode.core.redact import SecretRedactor
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.runtime.orchestration.team.team_coordinator import (
    TeamCoordinator,
    TemplateTeamSubmissionFactory,
)
from krelcode.runtime.orchestration.team.team_observability import (
    TeamObservationProjector,
    high_risk_audit_allows,
)
from krelcode.storage.team_store import LocalTeamStore


class SlowExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(1.0)
        return f"done:{task.task_id}"


def _template() -> RuntimeTask:
    credential = CredentialGrant(
        grant_id="credential-grant-1",
        references=(SecretReference(
            name="API_TOKEN",
            reference="vault://team/token",
        ),),
        env={"API_TOKEN": "do-not-persist-this-secret"},
    )
    return RuntimeTask(
        task_id="template",
        turn_id="template",
        message="governed team template",
        identity=RuntimeIdentity(
            principal_id="user-42",
            tenant_id="tenant-a",
            auth_method="oidc",
            metadata={
                "subject_kind": "person",
                "verified_principal_digest": "verified-principal-digest",
            },
        ),
        tool_allowlist=("read_file", "run_tests", "write_file"),
        capability_grant=TaskCapabilityGrant(
            grant_id="capability-grant-1",
            task_id="template",
            read_roots=("/workspace/project",),
            write_roots=("/workspace/project",),
        ),
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="governed team template",
        ),
        metadata={
            "approval_case_id": "approval-original",
            "policy_version": "policy-v7",
            "policy_decision_ids": ["decision-1"],
            "credential_grants": (credential,),
        },
    )


def _manifest() -> TeamManifest:
    return TeamManifest(
        team_id="team-governed",
        objective="ship a governed patch",
        owner_member_id="lead",
        final_approver="lead",
        metadata={"root_task_id": "business-task-root"},
        members=(
            TeamMember(
                agent_id="lead",
                role="coder",
                definition="coding-agent",
                capabilities=("code",),
                allowed_tools=("read_file", "run_tests", "write_file"),
                mcp_servers=("repo", "secrets"),
            ),
            TeamMember(
                agent_id="backup",
                role="coder",
                definition="coding-agent",
                capabilities=("code",),
                allowed_tools=("read_file", "run_tests"),
                mcp_servers=("repo",),
                metadata={"agent_version": "2.1.0"},
            ),
        ),
    )


def _coordinator(tmp_path: Path) -> TeamCoordinator:
    return TeamCoordinator(
        LocalTeamStore(tmp_path / "teams.json"),
        LocalTaskRuntime(max_concurrency=4),
        TemplateTeamSubmissionFactory(
            _template(), lambda member: SlowExecutor()),
    )


def test_authority_snapshot_is_typed_immutable_and_secret_free(
    tmp_path: Path,
) -> None:
    async def scenario() -> WorkItemAuthoritySnapshot:
        coordinator = _coordinator(tmp_path)
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="coder",
                required_capabilities=("code",),
            ),),
        )
        handles = coordinator.dispatch_ready("team-governed")
        item = coordinator.state("team-governed").work_item("change")
        assert item is not None
        snapshot = item.run().authority_snapshot
        assert snapshot is not None
        await coordinator.runtime.cancel(handles[0].task_id)
        return snapshot

    snapshot = asyncio.run(scenario())
    assert snapshot.ingress_principal.kind is SubjectKind.PERSON
    assert snapshot.agent_subject.kind is SubjectKind.AGENT
    assert snapshot.execution_subject.kind is SubjectKind.EXECUTION
    assert snapshot.team_manifest_version == 1
    assert snapshot.approval_case_id == "approval-original"
    assert snapshot.policy_version == "policy-v7"
    assert snapshot.allowed_tools == (
        "read_file", "run_tests", "write_file")
    assert snapshot.credential_grant_ids == ("credential-grant-1",)
    assert snapshot.capability_grant_id == "capability-grant-1"
    assert len(snapshot.credential_reference_fingerprints) == 1
    serialized = json.dumps(snapshot.to_dict(), sort_keys=True)
    assert "do-not-persist-this-secret" not in serialized
    with pytest.raises(TypeError):
        snapshot.metadata["mutated"] = "not-immutable"
    restored = WorkItemAuthoritySnapshot.from_dict(snapshot.to_dict())
    assert restored.digest == snapshot.digest
    assert restored.boundary == snapshot.boundary


def test_subject_refs_keep_person_service_agent_execution_distinct() -> None:
    verified = VerifiedPrincipal(
        principal_id="svc-ci",
        tenant_id="tenant-a",
        auth_method="mtls",
        source=PrincipalVerificationSource.MTLS,
        authenticated=True,
        metadata={"subject_kind": "service"},
    )
    service = SubjectRef.from_verified_principal(verified)
    agent = SubjectRef(
        kind=SubjectKind.AGENT,
        subject_id="coding-agent-1",
        agent_id="coding-agent-1",
    )
    execution = SubjectRef(
        kind=SubjectKind.EXECUTION,
        subject_id="run-1",
        execution_id="worker-1",
    )
    assert {
        service.kind, agent.kind, execution.kind,
    } == {
        SubjectKind.SERVICE, SubjectKind.AGENT, SubjectKind.EXECUTION,
    }
    assert service.digest != agent.digest


def test_reassignment_narrows_authority_links_runs_and_requires_approval(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path)
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="coder",
                required_capabilities=("code",),
                metadata={
                    "workspace_ref": "/workspace/project",
                    "data_scope": ("source", "tests"),
                },
            ),),
        )
        first_handles = coordinator.dispatch_ready("team-governed")
        first_item = coordinator.state("team-governed").work_item("change")
        assert first_item is not None
        first_run = first_item.run()
        assert first_run is not None
        assert first_run.trace_context is not None
        assert first_run.authority_snapshot is not None
        await asyncio.sleep(0.02)

        reassigned = await coordinator.reassign(
            "team-governed",
            "change",
            member_id="backup",
            reason="rotate execution subject",
        )
        assert reassigned.status is TeamWorkItemStatus.WAITING
        handoff = reassigned.handoffs[-1]
        assert handoff.authority_boundary == (
            first_run.authority_snapshot.boundary)
        assert handoff.authority_intersection is not None
        assert handoff.authority_intersection.reapproval_required
        assert handoff.authority_intersection.allowed_tools == (
            "read_file", "run_tests")
        assert handoff.authority_intersection.allowed_mcp_servers == (
            "repo",)
        assert handoff.authority_intersection.credential_grant_ids == ()
        assert any(
            blocker.kind.value == "approval"
            for blocker in reassigned.open_blockers
        )

        with pytest.raises(
            ValueError, match="Capability Grant"
        ):
            coordinator.approve_authority_reassignment(
                "team-governed",
                "change",
                actor_id="lead",
                approval_case_id="approval-incomplete",
            )
        approved = coordinator.approve_authority_reassignment(
            "team-governed",
            "change",
            actor_id="lead",
            approval_case_id="approval-reassigned",
            capability_grant_id="capability-grant-reissued",
            credential_grant_ids=("credential-grant-reissued",),
        )
        item = approved.work_item("change")
        assert item is not None
        assert item.status is TeamWorkItemStatus.READY
        second_handles = coordinator.dispatch_ready("team-governed")
        item = coordinator.state("team-governed").work_item("change")
        assert item is not None
        second_run = item.run()
        assert second_run is not None
        assert second_run.authority_snapshot is not None
        assert second_run.trace_context is not None
        assert second_run.authority_snapshot.agent_subject.subject_id == (
            "backup")
        assert second_run.authority_snapshot.approval_case_id == (
            "approval-reassigned")
        assert second_run.authority_snapshot.allowed_tools == (
            "read_file", "run_tests")
        assert second_run.authority_snapshot.credential_grant_ids == (
            "credential-grant-reissued",)
        assert second_run.authority_snapshot.capability_grant_id == (
            "capability-grant-reissued")
        runtime_state = coordinator.runtime.inspect(
            second_handles[0].task_id)
        assert runtime_state.capability_grant is not None
        assert runtime_state.capability_grant.grant_id == (
            "capability-grant-reissued")
        assert runtime_state.capability_grant.task_id == (
            second_handles[0].task_id)
        assert runtime_state.root_task_id == "business-task-root"
        assert second_run.trace_context.span_links[0].relation == (
            "work_item_run_predecessor")
        assert second_run.trace_context.trace.trace_id != (
            first_run.trace_context.trace.trace_id)
        handoff_message = next(
            message for message in coordinator.state(
                "team-governed").messages
            if message.kind.value == "handoff")
        assert handoff_message.trace_context == first_run.trace_context
        await coordinator.runtime.cancel(first_handles[0].task_id)
        await coordinator.runtime.cancel(second_handles[0].task_id)

    asyncio.run(scenario())


def test_team_trace_context_round_trip_and_audit_correlation() -> None:
    previous = TeamTraceContext.new_root(
        team_id="team-1",
        root_task_id="root-1",
        work_item_id="item-1",
        work_item_run_id="run-1",
    )
    link = TeamSpanLink(
        trace_id=previous.trace.trace_id,
        span_id=previous.trace.span_id,
        relation="parallel_member",
    )
    trace = TeamTraceContext.new_root(
        team_id="team-1",
        root_task_id="root-1",
        work_item_id="item-2",
        work_item_run_id="run-2",
        span_links=(link,),
    )
    restored = TeamTraceContext.from_dict(trace.to_dict())
    assert restored == trace
    audit = AuditCorrelation(
        correlation_id="audit-1",
        session_id=trace.session_id,
        trace_id=trace.trace.trace_id,
        team_id=trace.team_id,
        root_task_id=trace.root_task_id,
        work_item_id=trace.work_item_id,
        task_run_id=trace.work_item_run_id,
    ).as_dict()
    assert audit["team_id"] == "team-1"
    assert audit["task_run_id"] == "run-2"
    correlation = GatewayContext(
        request_id="gateway-request-1",
        metadata={
            "team_id": "team-1",
            "team_root_task_id": "root-1",
            "team_work_item_id": "item-2",
            "team_work_item_run_id": "run-2",
            "team_authority_digest": "authority-digest",
            "team_authority_boundary_id": "authority-boundary",
        },
    ).correlation()
    assert correlation.team_id == "team-1"
    assert correlation.root_task_id == "root-1"
    assert correlation.work_item_id == "item-2"
    assert correlation.task_run_id == "run-2"
    assert correlation.authority_digest == "authority-digest"
    assert correlation.authority_boundary_id == "authority-boundary"


def test_team_metrics_are_low_cardinality_and_costs_are_aggregated(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path)
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="coder",
                required_capabilities=("code",),
            ),),
        )
        handles = coordinator.dispatch_ready("team-governed")
        await coordinator.runtime.cancel(handles[0].task_id)
        item = coordinator.state("team-governed").work_item("change")
        assert item is not None
        run = item.run()
        assert run is not None
        coordinator.record_run_cost(
            "team-governed", run.run_id, cost_usd=0.25)
        coordinator.add_blocker(
            "team-governed",
            WorkItemBlocker(
                blocker_id="blocked-1",
                work_item_id="change",
                kind="tool",
                reason="waiting for tool",
            ),
        )
        report = coordinator.metrics("team-governed")
        by_name = {item.name: item for item in report.observations}
        assert "krelcode.team.known_cost" in by_name
        assert by_name["krelcode.team.known_cost"].value == 0.25
        for observation in report.observations:
            MetricObservation(
                observation.name,
                observation.value,
                labels=observation.labels,
                buckets=observation.buckets,
            )
            assert observation.name != "krelcode.team.work_item.id"
            assert not (
                set(observation.labels) & HIGH_CARDINALITY_LABELS)

    asyncio.run(scenario())


def test_team_observability_projection_redacts_and_fails_closed() -> None:
    policy = TeamObservabilityPolicy(
        sampling_ratio=0.0,
        capture_prompt_bodies=True,
    )
    projector = TeamObservationProjector(
        TeamObservabilityPolicy(capture_prompt_bodies=True),
        redactor=SecretRedactor(("super-secret-value",)),
    )
    projected = projector.project(
        {
            "status": "failed",
            "policy_version": "v7",
            "prompt_body": "contains super-secret-value",
            "tool_arguments": {"token": "not-captured"},
        },
        event_id="event-1",
        high_risk=True,
    )
    assert projected.recorded
    assert projected.payload["prompt_body"] == "contains ***"
    assert "tool_arguments" in projected.omitted_fields
    assert "not-captured" not in json.dumps(projected.to_dict())
    assert projector.project(
        {"status": "ok"},
        event_id="event-2",
    ).recorded
    low_volume = TeamObservationProjector(policy)
    assert not low_volume.project(
        {"status": "ok"},
        event_id="event-3",
    ).recorded
    assert not high_risk_audit_allows(
        policy,
        audit_persisted=False,
        audit_failed=True,
    )
    assert not high_risk_audit_allows(
        TeamObservabilityPolicy(),
        audit_persisted=False,
        audit_failed=False,
    )
