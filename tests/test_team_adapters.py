"""Heterogeneous team adapter probing, binding and artifact delivery."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.remote_task import RemoteTaskEventPage, RemoteTaskSnapshot
from krelcode.contracts.remote_agent import RemoteAgentDescriptor, RemoteTaskBinding, RemoteTaskRequest
from krelcode.contracts.remote_wire import RemoteTaskControl
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import (
    MemberAdapterManifest,
    MemberAvailability,
    TeamManifest,
    TeamMember,
    TeamMemberKind,
    TeamMemberRuntimeBinding,
    TeamState,
    TeamWorkItem,
)
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.gateway.remote_agent import RemoteAgentTaskExecutor
from krelcode.runtime.orchestration.team.team_adapters import (
    CodingAgentMemberAdapter,
    FrameworkAgentMemberAdapter,
    LocalTeamArtifactPublisher,
    PersonalAssistantMemberAdapter,
    TeamMemberAdapterRegistry,
)
from krelcode.runtime.orchestration.team.team_coordinator import (
    TeamCoordinator,
    TemplateTeamSubmissionFactory,
)
from krelcode.storage.artifact_store import LocalArtifactStore
from krelcode.storage.team_store import LocalTeamStore


class ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.task_id}"


class FakeRemoteTransport:
    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy

    async def describe(self, agent_id: str) -> RemoteAgentDescriptor:
        return RemoteAgentDescriptor(
            agent_id=agent_id,
            capabilities=("code",),
            healthy=self.healthy,
        )

    async def submit(self, request: RemoteTaskRequest) -> RemoteTaskBinding:
        raise NotImplementedError

    async def inspect(self, binding: RemoteTaskBinding) -> RemoteTaskSnapshot:
        raise NotImplementedError

    async def events(
        self,
        binding: RemoteTaskBinding,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> RemoteTaskEventPage:
        raise NotImplementedError

    async def control(
        self,
        binding: RemoteTaskBinding,
        action: RemoteTaskControl | str,
    ) -> RemoteTaskSnapshot:
        raise NotImplementedError

    async def wait(
        self,
        binding: RemoteTaskBinding,
        *,
        timeout: float | None = None,
    ) -> RemoteTaskSnapshot:
        raise NotImplementedError


def _template(task_id: str) -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="adapter template",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="adapter template",
        ),
    )


def _manifest(adapter_id: str) -> TeamManifest:
    return TeamManifest(
        team_id="adapter-team",
        objective="adapter delivery",
        owner_member_id="member-1",
        members=(
            TeamMember(
                agent_id="member-1",
                role="implementation",
                adapter_id=adapter_id,
                capabilities=("code",),
                allowed_tools=("read_file",),
            ),
        ),
    )


def test_coding_adapter_preflight_binding_and_artifact_boundary(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        artifact_root = tmp_path / "artifacts"
        artifact_store = LocalArtifactStore(artifact_root)
        publisher = LocalTeamArtifactPublisher(
            artifact_store, allowed_roots=(workspace,))
        runtime = LocalTaskRuntime()
        store = LocalTeamStore(tmp_path / "teams.json")
        adapter = CodingAgentMemberAdapter(
            adapter_id="coding-local",
            template=_template("template"),
            executor=ImmediateExecutor(),
        )
        registry = TeamMemberAdapterRegistry()
        registry.register(adapter)
        coordinator = TeamCoordinator(
            store,
            runtime,
            TemplateTeamSubmissionFactory(
                _template("template"),
                lambda member: ImmediateExecutor(),
            ),
            adapter_registry=registry,
        )
        manifest = _manifest("coding-local")
        coordinator.create_team(
            manifest,
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="implementation",
                required_capabilities=("code",),
                metadata={
                    "workspace_mode": "project",
                    "workspace_ref": str(workspace),
                },
            ),),
        )
        coordinator.register_adapter_manifest(
            "adapter-team", adapter.manifest)
        initial = coordinator.preflight(
            "adapter-team", "change", "member-1")
        assert not initial.allowed
        assert "adapter_probe_unhealthy" in initial.reasons

        probe = await coordinator.probe_member(
            "adapter-team",
            "member-1",
            workspace_ref=str(workspace),
        )
        assert probe.healthy()
        coordinator.record_runtime_binding(TeamMemberRuntimeBinding(
            binding_id="offline-binding",
            team_id="adapter-team",
            work_item_id="change",
            member_id="member-1",
            adapter_id="coding-local",
            workspace_ref=str(workspace),
            availability=MemberAvailability.OFFLINE,
            last_seen_at=0.0,
        ))
        assert "member_binding_stale" in coordinator.preflight(
            "adapter-team", "change", "member-1").reasons
        coordinator.record_runtime_binding(TeamMemberRuntimeBinding(
            binding_id="",
            team_id="adapter-team",
            work_item_id="change",
            member_id="member-1",
            adapter_id="coding-local",
            workspace_ref=str(workspace),
            availability=MemberAvailability.ONLINE,
        ))
        assert coordinator.preflight(
            "adapter-team", "change", "member-1").allowed
        handles = coordinator.dispatch_ready("adapter-team")
        assert len(handles) == 1
        await handles[0].wait()
        dispatched_state = coordinator.sync("adapter-team")
        binding = dispatched_state.runtime_binding("change")
        assert binding is not None
        assert binding.local_task_id == handles[0].task_id
        assert binding.workspace_ref == str(workspace)
        assert binding.communication_contract.semantics.value == (
            "s3_task_handle")
        assert binding.communication_negotiation is not None
        reloaded = LocalTeamStore(tmp_path / "teams.json").get(
            "adapter-team")
        assert reloaded is not None
        reloaded_binding = reloaded.runtime_binding("change")
        assert reloaded_binding is not None
        assert reloaded_binding.communication_negotiation is not None

        report = workspace / "report.md"
        report.write_text("# report\n", encoding="utf-8")
        delivery = coordinator.publish_artifact(
            "adapter-team",
            "change",
            "member-1",
            path=report,
            publisher=publisher,
            source_scope="project",
        )
        assert delivery.digest
        assert delivery.uri.startswith("sha256:")
        state = coordinator.state("adapter-team")
        item = state.work_item("change")
        assert item is not None
        assert item.artifact_refs == (delivery.artifact_id,)
        assert state.artifact_deliveries == (delivery,)

        outside = tmp_path / "private.txt"
        outside.write_text("secret", encoding="utf-8")
        with pytest.raises(PermissionError, match="Workspace"):
            publisher.publish(
                team_id="adapter-team",
                work_item=item,
                member=manifest.members[0],
                path=outside,
            )

    asyncio.run(scenario())


def test_framework_and_personal_adapters_expose_distinct_capabilities(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        remote_transport = FakeRemoteTransport()
        framework = FrameworkAgentMemberAdapter(
            adapter_id="framework-a2a",
            transport=remote_transport,
            agent_id="remote-coder",
            template=_template("remote-template"),
            supports_resume=True,
            executor_factory=lambda: RemoteAgentTaskExecutor(
                remote_transport, "remote-coder"),
        )
        framework_member = TeamMember(
            agent_id="remote-coder",
            role="implementation",
            adapter_id="framework-a2a",
            capabilities=("code",),
            endpoint="https://agent.example",
        )
        remote_probe = await framework.probe(
            framework_member,
            workspace_ref="remote",
        )
        assert remote_probe.healthy()
        assert framework.manifest.supports("resume")
        assert framework.manifest.supports_remote_task_binding
        remote_manifest = TeamManifest(
            team_id="remote-team",
            objective="remote change",
            owner_member_id="remote-coder",
            members=(framework_member,),
        )
        remote_item = TeamWorkItem(
            work_item_id="remote-change",
            objective="change",
            role="implementation",
            required_capabilities=("code",),
        )
        remote_submission = framework.build_submission(
            remote_manifest,
            remote_item,
            framework_member,
            TeamState(
                manifest=remote_manifest,
                work_items=(remote_item,),
            ),
        )
        assert remote_submission.communication_negotiation is not None
        assert remote_submission.communication_contract is not None

        personal_workspace = tmp_path / "personal-project"
        personal_workspace.mkdir()
        personal = PersonalAssistantMemberAdapter(
            adapter_id="personal-local",
            template=_template("personal-template"),
            executor=ImmediateExecutor(),
            workspace_ref=str(personal_workspace),
        )
        personal_member = TeamMember(
            agent_id="personal",
            role="implementation",
            adapter_id="personal-local",
            capabilities=("code",),
            allowed_tools=("read_file",),
        )
        personal_probe = await personal.probe(personal_member)
        assert personal_probe.healthy()
        personal_manifest = replace(
            _manifest("personal-local"),
            members=(
                *_manifest("personal-local").members,
                personal_member,
            ),
        )
        personal_item = TeamWorkItem(
            work_item_id="personal-change",
            objective="change",
            role="implementation",
            required_capabilities=("code",),
        )
        submission = personal.build_submission(
            personal_manifest,
            personal_item,
            personal_member,
            TeamState(
                manifest=personal_manifest,
                work_items=(personal_item,),
            ),
        )
        assert submission.task.tool_allowlist == ("read_file",)
        assert submission.workspace_ref == str(personal_workspace)

    asyncio.run(scenario())
