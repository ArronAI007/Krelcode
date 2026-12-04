"""Dynamic candidate discovery with deterministic team routing."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.remote_task import RemoteAgentTrustEvidence
from krelcode.contracts.remote_agent import RemoteAgentDescriptor
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import TeamManifest, TeamMember, TeamWorkItem
from krelcode.gateway.agent_routing import AgentRoute, AgentRouteHealth
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.runtime.orchestration.team.team_coordinator import (
    TeamCoordinator,
    TemplateTeamSubmissionFactory,
)
from krelcode.runtime.orchestration.team.team_routing import (
    TeamDynamicRouter,
    TeamRoutingProposal,
)
from krelcode.storage.team_store import LocalTeamStore


class ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.executor}"


def _template() -> RuntimeTask:
    return RuntimeTask(
        task_id="template",
        turn_id="template",
        message="routing template",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="routing template",
        ),
    )


def _members() -> tuple[TeamMember, ...]:
    return (
        TeamMember(
            agent_id="lead",
            role="coder",
            capabilities=("code",),
        ),
        TeamMember(
            agent_id="backup",
            role="coder",
            capabilities=("code",),
        ),
    )


def test_invalid_model_candidate_cannot_bypass_health_and_trust() -> None:
    router = TeamDynamicRouter(
        descriptors={
            "lead": RemoteAgentDescriptor(
                agent_id="lead",
                healthy=False,
                trust_evidence=RemoteAgentTrustEvidence(
                    card_digest="lead-card",
                    verified=True,
                    expires_at=time.time() + 300,
                ),
            ),
            "backup": RemoteAgentDescriptor(
                agent_id="backup",
                healthy=True,
                trust_evidence=RemoteAgentTrustEvidence(
                    card_digest="backup-card",
                    verified=True,
                    expires_at=time.time() + 300,
                ),
            ),
        },
        routes={
            "backup": AgentRoute(
                name="backup",
                executor=ImmediateExecutor(),
                capability_tags=("code",),
                health=AgentRouteHealth.HEALTHY,
            ),
        },
    )
    decision = router.select(
        _members(),
        TeamWorkItem(
            work_item_id="change",
            objective="change code",
            role="coder",
            required_capabilities=("code",),
        ),
        proposal=TeamRoutingProposal(
            candidate_member_ids=("lead",),
            reason="model prefers lead",
        ),
    )
    assert decision.selected_member_id == "backup"
    assert "agent_card_unhealthy" in decision.rejected["lead"]
    assert decision.proposal_applied is False
    assert "invalid_proposals_rejected" in decision.reasons


def test_coordinator_persists_routing_decision_in_work_item_run(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        router = TeamDynamicRouter(
            routes={
                "backup": AgentRoute(
                    name="backup",
                    executor=ImmediateExecutor(),
                    capability_tags=("code",),
                    priority=10,
                ),
            },
        )
        coordinator = TeamCoordinator(
            LocalTeamStore(tmp_path / "teams.json"),
            LocalTaskRuntime(),
            TemplateTeamSubmissionFactory(
                _template(), lambda member: ImmediateExecutor()),
            dynamic_router=router,
        )
        coordinator.create_team(
            TeamManifest(
                team_id="team-1",
                objective="route work",
                owner_member_id="lead",
                members=_members(),
            ),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="coder",
                required_capabilities=("code",),
                metadata={
                    "routing_proposal": {
                        "candidate_member_ids": ["backup"],
                        "reason": "reviewed candidate",
                    },
                },
            ),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await handles[0].wait()
        item = coordinator.sync("team-1").work_item("change")
        assert item is not None
        assert item.owner_member_id == "backup"
        decision = item.runs[0].metadata["routing_decision"]
        assert isinstance(decision, dict)
        assert decision["selected_member_id"] == "backup"
        assert decision["proposal_applied"] is True

    asyncio.run(scenario())
