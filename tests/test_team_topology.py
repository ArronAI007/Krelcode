"""Deterministic team topology selection and topology-specific rules."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import (
    TeamFinding,
    TeamManifest,
    TeamMember,
    TeamTopology,
    TeamWorkItem,
    TopologySelectionContext,
)
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.runtime.orchestration.team.team_coordinator import (
    TeamCoordinator,
    TemplateTeamSubmissionFactory,
)
from krelcode.runtime.orchestration.team.team_topology import TeamTopologyPolicy
from krelcode.storage.team_store import LocalTeamStore


class ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.task_id}"


def _template() -> RuntimeTask:
    return RuntimeTask(
        task_id="template",
        turn_id="template",
        message="topology template",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="topology template",
        ),
    )


def _coordinator(tmp_path: Path) -> TeamCoordinator:
    return TeamCoordinator(
        LocalTeamStore(tmp_path / "teams.json"),
        LocalTaskRuntime(),
        TemplateTeamSubmissionFactory(
            _template(), lambda member: ImmediateExecutor()),
    )


def _manifest(
    team_id: str = "team-1",
    *,
    owner: str = "lead",
    arbitration: str = "",
    parent: str = "",
    subteams: tuple[str, ...] = (),
) -> TeamManifest:
    return TeamManifest(
        team_id=team_id,
        objective="coordinate work",
        owner_member_id=owner,
        arbitration_member_id=arbitration,
        parent_team_id=parent,
        subteam_ids=subteams,
        members=(
            TeamMember(
                agent_id=owner,
                role="implementer",
                capabilities=("code",),
            ),
            TeamMember(
                agent_id="reviewer",
                role="reviewer",
                capabilities=("review",),
            ),
        ),
    )


def test_topology_policy_uses_collaboration_properties_not_rank() -> None:
    policy = TeamTopologyPolicy()
    supervisor = policy.select(TopologySelectionContext(
        shared_write_workspace=True,
        all_read_only=False,
        independent_worktrees=False,
        arbitration_available=True,
    ))
    peer = policy.select(TopologySelectionContext(
        shared_write_workspace=False,
        all_read_only=True,
        independent_worktrees=False,
        arbitration_available=True,
    ))
    peer_without_arbiter = policy.select(TopologySelectionContext(
        shared_write_workspace=False,
        all_read_only=True,
        arbitration_available=False,
    ))
    hierarchical = policy.select(TopologySelectionContext(
        shared_write_workspace=True,
        stable_subteam_count=2,
        independent_acceptance_boundaries=2,
    ))

    assert supervisor.topology is TeamTopology.SUPERVISOR_WORKER
    assert peer.topology is TeamTopology.PEER
    assert peer_without_arbiter.topology is TeamTopology.SUPERVISOR_WORKER
    assert "peer_arbitration_missing" in peer_without_arbiter.reasons
    assert hierarchical.topology is TeamTopology.HIERARCHICAL


def test_coordinator_persists_policy_decision_and_peer_arbitration(
    tmp_path: Path,
) -> None:
    coordinator = _coordinator(tmp_path)
    state = coordinator.create_team(
        _manifest(arbitration="reviewer"),
        (TeamWorkItem(
            work_item_id="review-a",
            objective="review",
            role="reviewer",
            required_capabilities=("review",),
            metadata={"workspace_access": "read_only"},
        ),),
    )
    assert state.manifest.topology is TeamTopology.PEER
    decision = state.manifest.metadata["topology_decision"]
    assert decision["topology"] == "peer"
    assert "explicit_arbitration_available" in decision["reasons"]

    finding = TeamFinding(
        finding_id="",
        work_item_id="review-a",
        author_member_id="reviewer",
        severity="high",
        claim="conflicting review",
        blocking=True,
    )
    state = coordinator.add_finding("team-1", finding)
    assert state.open_conflicts[0].owner_member_id == "reviewer"
    assert state.open_conflicts[0].escalation_target == "reviewer"


def test_hierarchical_parent_waits_for_child_team_acceptance(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path)
        coordinator.create_team(
            _manifest(subteams=("sub-a", "sub-b")),
            (),
            topology_context=TopologySelectionContext(
                shared_write_workspace=True,
                stable_subteam_count=2,
                independent_acceptance_boundaries=2,
            ),
        )
        for team_id in ("sub-a", "sub-b"):
            coordinator.create_team(
                _manifest(team_id, parent="team-1"),
                (),
            )

        projection = coordinator.completion("team-1")
        assert not projection.can_complete
        assert "subteam_incomplete:sub-a" in projection.blockers
        assert "subteam_incomplete:sub-b" in projection.blockers

        for team_id in ("sub-a", "sub-b"):
            coordinator.accept_team(
                team_id,
                actor_id="lead",
                evidence_refs=(),
            )
        projection = coordinator.completion("team-1")
        assert projection.can_complete

    asyncio.run(scenario())
