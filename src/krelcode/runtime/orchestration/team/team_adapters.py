"""Heterogeneous member adapters and workspace-safe artifact delivery."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from ....contracts.artifact import ArtifactStorePort
from ....contracts.communication import CommunicationContract
from krelcode.contracts.communication_derivation import negotiate_communication_contract
from ....contracts.remote_task import RemoteAgentTransportPort
from krelcode.contracts.remote_agent import RemoteAgentDescriptor
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from ....contracts.team import (
    MemberAdapterManifest,
    MemberAdapterOperation,
    MemberAdapterProbe,
    MemberAvailability,
    TeamArtifactDelivery,
    TeamArtifactStatus,
    TeamManifest,
    TeamMember,
    TeamMemberRuntimeBinding,
    TeamState,
    TeamWorkItem,
)
from .team_coordinator import (
    TeamRuntimeSubmission,
    TemplateTeamSubmissionFactory,
)


class TeamArtifactPublisherPort(Protocol):
    def publish(
        self,
        *,
        team_id: str,
        work_item: TeamWorkItem,
        member: TeamMember,
        path: Path,
        source_scope: str = "",
    ) -> TeamArtifactDelivery: ...


class LocalTeamArtifactPublisher:
    """Copy explicitly allowed files into the shared Artifact Store."""

    def __init__(
        self,
        artifact_store: ArtifactStorePort,
        *,
        allowed_roots: Sequence[Path],
        max_file_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self.artifact_store = artifact_store
        self.allowed_roots = tuple(
            Path(root).expanduser().resolve() for root in allowed_roots)
        self.max_file_bytes = max(1, int(max_file_bytes))

    def publish(
        self,
        *,
        team_id: str,
        work_item: TeamWorkItem,
        member: TeamMember,
        path: Path,
        source_scope: str = "",
    ) -> TeamArtifactDelivery:
        source = Path(path).expanduser().resolve()
        if not self.allowed_roots or not any(
            source.is_relative_to(root) for root in self.allowed_roots
        ):
            raise PermissionError(
                f"Artifact source 超出团队允许的 Workspace: {source}")
        if not source.is_file():
            raise FileNotFoundError(source)
        size = source.stat().st_size
        if size > self.max_file_bytes:
            raise ValueError(
                f"Artifact 超过交付上限: {size} > {self.max_file_bytes}")
        data = source.read_bytes()
        ref = self.artifact_store.put(
            data,
            media_type=_media_type(source),
            name=source.name,
            creator=member.agent_id,
            source=f"team:{team_id}:{work_item.work_item_id}",
            task_id=work_item.runtime_task_id,
            metadata={
                "team_id": team_id,
                "work_item_id": work_item.work_item_id,
                "member_id": member.agent_id,
                "source_scope": source_scope,
            },
        )
        return TeamArtifactDelivery(
            delivery_id="",
            team_id=team_id,
            work_item_id=work_item.work_item_id,
            member_id=member.agent_id,
            artifact_id=ref.artifact_id,
            digest=ref.digest,
            uri=ref.artifact_id,
            media_type=ref.media_type,
            name=ref.name,
            size_bytes=ref.size,
            status=TeamArtifactStatus.READY,
            source_scope=source_scope,
            metadata={"source_name": source.name},
        )


class TeamMemberAdapterPort(Protocol):
    @property
    def manifest(self) -> MemberAdapterManifest: ...

    async def probe(
        self,
        member: TeamMember,
        *,
        workspace_ref: str = "",
    ) -> MemberAdapterProbe: ...

    def build_submission(
        self,
        manifest: TeamManifest,
        work_item: TeamWorkItem,
        member: TeamMember,
        state: TeamState,
    ) -> TeamRuntimeSubmission: ...


class TeamMemberAdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, TeamMemberAdapterPort] = {}

    def register(self, adapter: TeamMemberAdapterPort) -> None:
        existing = self._adapters.get(adapter.manifest.adapter_id)
        if existing is not None and existing is not adapter:
            raise ValueError(
                f"Member adapter 已注册: {adapter.manifest.adapter_id}")
        self._adapters[adapter.manifest.adapter_id] = adapter

    def get(self, adapter_id: str) -> TeamMemberAdapterPort | None:
        return self._adapters.get(str(adapter_id or ""))

    def require(self, adapter_id: str) -> TeamMemberAdapterPort:
        adapter = self.get(adapter_id)
        if adapter is None:
            raise KeyError(f"未知 Member adapter: {adapter_id}")
        return adapter


class CodingAgentMemberAdapter:
    """Local Coding Agent using its native harness and Team tool scope."""

    def __init__(
        self,
        *,
        adapter_id: str,
        template: RuntimeTask,
        executor: RuntimeTaskExecutorPort,
        probe_checks: (
            Callable[[TeamMember, str], Mapping[str, bool]] | None
        ) = None,
    ) -> None:
        self._manifest = MemberAdapterManifest(
            adapter_id=adapter_id,
            protocol="local-coding-agent",
            operations=(
                MemberAdapterOperation.SUBMIT,
                MemberAdapterOperation.OBSERVE,
                MemberAdapterOperation.CANCEL,
                MemberAdapterOperation.UPLOAD_ARTIFACT,
            ),
            workspace_modes=("project", "worktree", "read_write"),
            output_modes=("text", "artifact"),
        )
        self.template = template
        self.executor = executor
        self.probe_checks = probe_checks

    @property
    def manifest(self) -> MemberAdapterManifest:
        return self._manifest

    async def probe(
        self,
        member: TeamMember,
        *,
        workspace_ref: str = "",
    ) -> MemberAdapterProbe:
        checks = {
            "identity": bool(member.agent_id),
            "workspace": bool(workspace_ref),
            "submit": True,
            "artifact_upload": True,
        }
        if self.probe_checks is not None:
            checks.update(self.probe_checks(member, workspace_ref))
        return MemberAdapterProbe(
            probe_id="",
            adapter_id=self.manifest.adapter_id,
            member_id=member.agent_id,
            expires_at=time.time() + 300.0,
            checks=checks,
            availability=(
                MemberAvailability.ONLINE
                if all(checks.values()) else MemberAvailability.UNKNOWN
            ),
        )

    def build_submission(
        self,
        manifest: TeamManifest,
        work_item: TeamWorkItem,
        member: TeamMember,
        state: TeamState,
    ) -> TeamRuntimeSubmission:
        factory = TemplateTeamSubmissionFactory(
            self.template, lambda _: self.executor)
        submission = factory.build(manifest, work_item, member, state)
        return replace(
            submission,
            session_id=str(member.metadata.get("session_id") or ""),
            workspace_ref=(
                str(work_item.metadata.get("workspace_ref") or "")
                or str(member.metadata.get("workspace_ref") or "")
            ),
            environment_ref=str(
                member.metadata.get("environment_ref") or ""),
        )


class FrameworkAgentMemberAdapter:
    """Existing framework Agent connected through RemoteAgentTransportPort."""

    def __init__(
        self,
        *,
        adapter_id: str,
        transport: RemoteAgentTransportPort,
        agent_id: str,
        template: RuntimeTask,
        supports_resume: bool = False,
        executor_factory: Callable[[], RuntimeTaskExecutorPort] | None = None,
    ) -> None:
        operations = [
            MemberAdapterOperation.SUBMIT,
            MemberAdapterOperation.OBSERVE,
            MemberAdapterOperation.CANCEL,
        ]
        if supports_resume:
            operations.append(MemberAdapterOperation.RESUME)
        self._manifest = MemberAdapterManifest(
            adapter_id=adapter_id,
            protocol="a2a",
            operations=tuple(operations),
            workspace_modes=("remote",),
            input_modes=("text", "artifact"),
            output_modes=("text", "artifact"),
            auth_schemes=("bearer",),
            supports_session_continuation=supports_resume,
            supports_remote_task_binding=True,
        )
        self.transport = transport
        self.agent_id = agent_id
        self.template = template
        self.executor_factory = executor_factory
        self._last_descriptor: RemoteAgentDescriptor | None = None

    @property
    def manifest(self) -> MemberAdapterManifest:
        return self._manifest

    async def probe(
        self,
        member: TeamMember,
        *,
        workspace_ref: str = "",
    ) -> MemberAdapterProbe:
        try:
            descriptor = await self.transport.describe(self.agent_id)
        except Exception as exc:
            return MemberAdapterProbe(
                probe_id="",
                adapter_id=self.manifest.adapter_id,
                member_id=member.agent_id,
                checks={"describe": False},
                availability=MemberAvailability.OFFLINE,
                details=f"{type(exc).__name__}: {exc}",
            )
        self._last_descriptor = descriptor
        checks = {
            "describe": True,
            "healthy": descriptor.healthy,
            "capabilities": set(member.capabilities).issubset(
                descriptor.capabilities),
            "workspace": (
                not workspace_ref
                or "remote" in self.manifest.workspace_modes),
        }
        return MemberAdapterProbe(
            probe_id="",
            adapter_id=self.manifest.adapter_id,
            member_id=member.agent_id,
            expires_at=time.time() + 120.0,
            checks=checks,
            availability=(
                MemberAvailability.ONLINE
                if all(checks.values()) else MemberAvailability.UNKNOWN
            ),
        )

    def build_submission(
        self,
        manifest: TeamManifest,
        work_item: TeamWorkItem,
        member: TeamMember,
        state: TeamState,
    ) -> TeamRuntimeSubmission:
        executor_factory = self.executor_factory
        if executor_factory is None:
            raise RuntimeError(
                "FrameworkAgentMemberAdapter 需要注入远程执行器工厂")
        factory = TemplateTeamSubmissionFactory(
            self.template,
            lambda _: executor_factory(),
        )
        submission = factory.build(
            manifest, work_item, member, state)
        descriptor = self._last_descriptor
        if descriptor is not None:
            communication_raw = self.template.metadata.get(
                "communication_contract")
            requested = CommunicationContract.from_dict(
                communication_raw
                if isinstance(communication_raw, Mapping) else None,
            )
            negotiation = negotiate_communication_contract(
                descriptor.communication_contract,
                requested,
                selected_update_mode="remote",
            )
            submission = replace(
                submission,
                communication_contract=negotiation.effective_contract,
                communication_negotiation=negotiation,
            )
        return replace(
            submission,
            session_id=str(member.metadata.get("session_id") or ""),
            workspace_ref=str(
                member.metadata.get("workspace_ref") or ""),
            environment_ref=str(
                member.metadata.get("environment_ref") or ""),
        )


class PersonalAssistantMemberAdapter:
    """Restricted local workspace assistant; personal tools are opt-in."""

    def __init__(
        self,
        *,
        adapter_id: str,
        template: RuntimeTask,
        executor: RuntimeTaskExecutorPort,
        workspace_ref: str,
        supports_session_continuation: bool = True,
    ) -> None:
        self._manifest = MemberAdapterManifest(
            adapter_id=adapter_id,
            protocol="local-workspace-assistant",
            operations=(
                MemberAdapterOperation.SUBMIT,
                MemberAdapterOperation.OBSERVE,
                MemberAdapterOperation.CANCEL,
                MemberAdapterOperation.UPLOAD_ARTIFACT,
            ),
            workspace_modes=("personal-project", "read_only", "read_write"),
            output_modes=("text", "artifact"),
            supports_session_continuation=supports_session_continuation,
        )
        self.template = template
        self.executor = executor
        self.workspace_ref = workspace_ref

    @property
    def manifest(self) -> MemberAdapterManifest:
        return self._manifest

    async def probe(
        self,
        member: TeamMember,
        *,
        workspace_ref: str = "",
    ) -> MemberAdapterProbe:
        selected = workspace_ref or self.workspace_ref
        checks = {
            "workspace_configured": bool(selected),
            "workspace_exists": (
                bool(selected) and Path(selected).expanduser().is_dir()),
            "explicit_team_tools": bool(member.allowed_tools),
            "submit": True,
        }
        return MemberAdapterProbe(
            probe_id="",
            adapter_id=self.manifest.adapter_id,
            member_id=member.agent_id,
            expires_at=time.time() + 60.0,
            checks=checks,
            availability=(
                MemberAvailability.ONLINE
                if all(checks.values()) else MemberAvailability.OFFLINE
            ),
        )

    def build_submission(
        self,
        manifest: TeamManifest,
        work_item: TeamWorkItem,
        member: TeamMember,
        state: TeamState,
    ) -> TeamRuntimeSubmission:
        if not member.allowed_tools:
            raise ValueError(
                "PersonalAssistant 任务必须显式配置 team tool allowlist")
        factory = TemplateTeamSubmissionFactory(
            self.template, lambda _: self.executor)
        submission = factory.build(
            manifest, work_item, member, state)
        return replace(
            submission,
            workspace_ref=(
                str(work_item.metadata.get("workspace_ref") or "")
                or self.workspace_ref),
        )


def _media_type(path: Path) -> str:
    return {
        ".json": "application/json",
        ".md": "text/markdown",
        ".txt": "text/plain",
        ".patch": "text/x-diff",
        ".diff": "text/x-diff",
    }.get(path.suffix.lower(), "application/octet-stream")


__all__ = [
    "CodingAgentMemberAdapter",
    "FrameworkAgentMemberAdapter",
    "LocalTeamArtifactPublisher",
    "PersonalAssistantMemberAdapter",
    "TeamArtifactPublisherPort",
    "TeamMemberAdapterPort",
    "TeamMemberAdapterRegistry",
]
