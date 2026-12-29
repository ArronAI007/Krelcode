"""Task-level Environment lifecycle orchestration."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Optional

from krelcode.contracts.artifact import ArtifactRef, ArtifactStorePort
from krelcode.contracts.credentials import CredentialBrokerPort
from krelcode.contracts.environment import (
    ContainerSessionPolicy,
    ContainerSessionRef,
    ContainerSessionState,
    EnvironmentCreateRequest,
    EnvironmentInstance,
    EnvironmentRuntimePort,
    EnvironmentSnapshotRef,
    EnvironmentState,
    container_session_policy_for,
)
from krelcode.contracts.environment_models import (
    CleanupMode,
    EnvironmentContract,
    EnvironmentKind,
)
from krelcode.contracts.environment_runtime import ArtifactTransferPolicy, EnvironmentCompletion, EnvironmentDeploymentMode, EnvironmentLease, EnvironmentLifecyclePhase, EnvironmentLoadProfile
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.egress import EgressProxyPort
from .artifacts import EnvironmentArtifactTransfer
from .conformance import EnvironmentContractConformance
from .events import EnvironmentEventRecorder
from .resources import EnvironmentResourceRegistry
from .workspace import (
    build_task_workspace_manifest,
    transfer_directories,
    verify_task_workspace,
)
from krelcode.execution.safety.sandbox_runtime import (
    ContainerSessionManager,
)

class EnvironmentLifecycleError(RuntimeError):
    pass

def _elapsed_ms(started: float) -> float:
    return max(0.0, (time.perf_counter() - started) * 1000.0)

def _capability_grant(
    contract: EnvironmentContract,
    metadata: Optional[Mapping[str, object]] = None,
) -> TaskCapabilityGrant | None:
    raw = (
        (metadata or {}).get("capability_grant")
        or contract.metadata.get("capability_grant")
    )
    if not isinstance(raw, Mapping):
        return None
    try:
        return TaskCapabilityGrant.from_mapping(raw)
    except (TypeError, ValueError):
        return None

class EnvironmentLifecycleDriver:
    def __init__(
        self,
        provisioner: EnvironmentRuntimePort,
        *,
        artifact_store: Optional[ArtifactStorePort] = None,
        evidence_store: object | None = None,
        credential_broker: Optional[CredentialBrokerPort] = None,
        egress_proxy: Optional[EgressProxyPort] = None,
        event_recorder: Optional[EnvironmentEventRecorder] = None,
        artifact_policy: Optional[ArtifactTransferPolicy] = None,
        strict_contract: bool = True,
        workspace_root: Optional[Path] = None,
        resources: Optional[EnvironmentResourceRegistry] = None,
        container_sessions: Optional[ContainerSessionManager] = None,
    ) -> None:
        self.provisioner = provisioner
        self.container_sessions = container_sessions
        self.credential_broker = credential_broker
        self.egress_proxy = egress_proxy
        self.events = event_recorder or EnvironmentEventRecorder(None)
        self.artifact_transfer = EnvironmentArtifactTransfer(
            artifact_store,
            evidence_store=evidence_store,
        )
        self.artifact_policy = artifact_policy or ArtifactTransferPolicy()
        self.strict_contract = bool(strict_contract)
        self.workspace_root = workspace_root
        self.resources = resources
        self.conformance = EnvironmentContractConformance()
    def attach_state_object_catalog(self, catalog: object) -> None:
        if self.artifact_transfer.evidence_store is None:
            return
        setattr(
            self.artifact_transfer.evidence_store,
            "state_object_catalog",
            catalog,
        )
    async def start(
        self,
        contract: EnvironmentContract,
        *,
        task_id: str = "",
        session_id: str = "",
        deployment_mode: EnvironmentDeploymentMode | str = (
            EnvironmentDeploymentMode.USE_SANDBOX),
        load_profile: EnvironmentLoadProfile | str = (
            EnvironmentLoadProfile.TOOL_EXECUTION),
        restore_snapshot: Optional[EnvironmentSnapshotRef] = None,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> EnvironmentLease:
        strategy = EnvironmentDeploymentMode(deployment_mode)
        profile = EnvironmentLoadProfile(load_profile)
        capabilities_getter = getattr(self.provisioner, "capabilities", None)
        if callable(capabilities_getter):
            report = self.conformance.check(
                contract,
                capabilities_getter(),
                workspace_root=self.workspace_root,
                deployment_mode=strategy,
                load_profile=profile,
                fail_closed=self.strict_contract,
                capability_grant=_capability_grant(contract, metadata),
            )
            if self.strict_contract and not report.allowed:
                raise EnvironmentLifecycleError(
                    "Environment Contract 不满足执行后端: "
                    + "; ".join(report.errors))
            metadata = {
                **dict(metadata or {}),
                "isolation_conformance": report.to_dict(),
            }
        create_started = time.perf_counter()
        instance = await self.provisioner.create(EnvironmentCreateRequest(
            contract=contract,
            task_id=task_id,
            session_id=session_id,
            metadata={
                "deployment_mode": strategy.value,
                "skip_snapshot_on_start": restore_snapshot is not None,
                **dict(metadata or {}),
            },
        ))
        create_duration_ms = _elapsed_ms(create_started)
        egress_grant = None
        if (
            self.egress_proxy is not None
            and contract.network.allowed_domains
        ):
            egress_grant = self.egress_proxy.issue(
                task_id=task_id,
                environment_id=instance.instance_id,
                allowed_domains=contract.network.allowed_domains,
                ttl_seconds=int(
                    contract.timeout_seconds or 300),
            )
            update = getattr(self.provisioner, "update_metadata", None)
            if callable(update):
                instance = await update(
                    instance.instance_id,
                    {"egress_proxy_grant": egress_grant.to_dict()},
                )
            metadata = {
                **dict(metadata or {}),
                "egress_proxy_grant": egress_grant.to_dict(),
            }
        trace_detail = {
            key: (metadata or {}).get(key)
            for key in (
                "template_id", "template_version", "template_digest",
                "dependency_lock_digest", "base_snapshot_id",
                "base_snapshot_digest", "reset_generation",
                "reuse_ticket", "isolation_conformance",
                "egress_proxy_grant",
            )
            if (metadata or {}).get(key) not in (None, "")
        }
        await self.events.emit_async(
            environment_id=instance.instance_id,
            action="create",
            state=instance.state,
            phase=EnvironmentLifecyclePhase.CREATE,
            duration_ms=create_duration_ms,
            task_id=task_id,
            session_id=session_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            detail=trace_detail,
        )
        if restore_snapshot is not None:
            if restore_snapshot.contract_digest != instance.contract_digest:
                try:
                    await self.provisioner.dispose(instance.instance_id)
                finally:
                    raise EnvironmentLifecycleError(
                        "Workspace Snapshot 与当前 Environment Contract 不一致")
            restore_started = time.perf_counter()
            instance = await self.provisioner.restore(
                instance.instance_id, restore_snapshot)
            await self.events.emit_async(
                environment_id=instance.instance_id,
                action="restore",
                state=instance.state,
                phase=EnvironmentLifecyclePhase.RESTORE,
                duration_ms=_elapsed_ms(restore_started),
                task_id=task_id,
                session_id=session_id,
                contract_digest=instance.contract_digest,
                backend=instance.backend,
                detail={
                    "snapshot_id": restore_snapshot.snapshot_id,
                    "workspace_digest": restore_snapshot.workspace_digest,
                    **trace_detail,
                },
            )
        prepare_started = time.perf_counter()
        instance = await self.provisioner.prepare(instance.instance_id)
        await self.events.emit_async(
            environment_id=instance.instance_id,
            action="prepare",
            state=instance.state,
            phase=EnvironmentLifecyclePhase.PREPARE,
            duration_ms=_elapsed_ms(prepare_started),
            task_id=task_id,
            session_id=session_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            detail=trace_detail,
        )
        if (
            self.container_sessions is not None
            and self._persistent_container_requested(contract, metadata)
        ):
            instance, session_metadata = await self._start_container_session(
                contract,
                instance,
                task_id=task_id,
                session_id=session_id,
                metadata=metadata,
            )
            metadata = {**dict(metadata or {}), **session_metadata}
        try:
            await self.bind_environment(instance)
        except Exception:
            try:
                await self.provisioner.dispose(instance.instance_id)
            finally:
                raise
        return EnvironmentLease(
            lease_id="",
            task_id=task_id,
            session_id=session_id,
            contract=contract,
            instance=instance,
            deployment_mode=profile,
            deployment_strategy=strategy,
            expires_at=instance.expires_at,
            metadata=metadata or {},
        )

    @staticmethod
    def _persistent_container_requested(
        contract: EnvironmentContract,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> bool:
        if EnvironmentKind(contract.kind) is not EnvironmentKind.CONTAINER:
            return False
        flag = (
            (metadata or {}).get("persistent_container_session")
            if (metadata or {}).get("persistent_container_session") is not None
            else contract.metadata.get("persistent_container_session")
        )
        return bool(flag)
    async def _start_container_session(
        self,
        contract: EnvironmentContract,
        instance: EnvironmentInstance,
        *,
        task_id: str,
        session_id: str,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> tuple[EnvironmentInstance, dict[str, object]]:
        if self.container_sessions is None:
            return instance, {}
        session_key = str(session_id or instance.session_id or "")
        policy = container_session_policy_for(
            contract,
            task_id=task_id or instance.task_id,
            session_id=session_key,
            enabled=True,
            remove_on_success=bool(
                contract.metadata.get("container_remove_on_success", True)),
            retain_on_failure=bool(
                contract.metadata.get("container_retain_on_failure", True)),
            retention_days=int(str(
                contract.metadata.get("container_retention_days") or 7)),
            workspace_host_path=instance.workspace_root,
        )
        started = time.perf_counter()
        existing_ref = None
        raw_existing = (metadata or {}).get("container_session")
        if isinstance(raw_existing, Mapping):
            try:
                existing_ref = ContainerSessionRef.from_mapping(raw_existing)
            except (TypeError, ValueError):
                existing_ref = None
        try:
            ref = self.container_sessions.ensure(
                policy,
                existing_ref,
                network_allowed=contract.network.permits_network,
                environment_id=instance.instance_id,
                session_id=session_key or policy.container_name,
            )
        except Exception as exc:
            await self.provisioner.dispose(instance.instance_id)
            raise EnvironmentLifecycleError(
                f"container session start failed: "
                f"{type(exc).__name__}: {exc}") from exc
        session_metadata: dict[str, object] = {
            "container_session": ref.to_dict(),
            "container_session_policy": policy.to_dict(),
        }
        updater = getattr(self.provisioner, "update_metadata", None)
        if callable(updater):
            instance = await updater(
                instance.instance_id, session_metadata)
        await self.events.emit_async(
            environment_id=instance.instance_id,
            action="container_session_started",
            state=instance.state,
            phase=EnvironmentLifecyclePhase.BIND,
            duration_ms=_elapsed_ms(started),
            task_id=task_id,
            session_id=session_key,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            detail={
                "container_name": ref.container_name,
                "workspace_volume": ref.workspace_volume,
                "workspace_bind_source": ref.workspace_bind_source,
                "workspace_mount": ref.workspace_mount,
                "state": ContainerSessionState(ref.state).value,
            },
        )
        return instance, session_metadata
    async def _finish_container_session(
        self,
        lease: EnvironmentLease,
        instance: EnvironmentInstance,
        *,
        success: bool,
    ) -> tuple[EnvironmentInstance, list[str]]:
        warnings: list[str] = []
        if self.container_sessions is None:
            return instance, warnings
        raw_ref = (
            lease.metadata.get("container_session")
            or instance.metadata.get("container_session")
        )
        if not isinstance(raw_ref, Mapping):
            return instance, warnings
        try:
            ref = ContainerSessionRef.from_mapping(raw_ref)
        except (TypeError, ValueError) as exc:
            warnings.append(
                f"container session metadata invalid: "
                f"{type(exc).__name__}: {exc}")
            return instance, warnings
        raw_policy = (
            lease.metadata.get("container_session_policy")
            or instance.metadata.get("container_session_policy")
        )
        policy = (
            ContainerSessionPolicy.from_mapping(raw_policy)
            if isinstance(raw_policy, Mapping) else ContainerSessionPolicy(
                enabled=True, container_name=ref.container_name,
                workspace_volume=ref.workspace_volume,
                workspace_bind_source=ref.workspace_bind_source,
                workspace_mount=ref.workspace_mount,
                image_reference=ref.image_reference))
        started = time.perf_counter()
        new_state = ContainerSessionState.RETAINED
        action = "container_session_retained"
        try:
            if success and policy.remove_on_success:
                self.container_sessions.cleanup(
                    ref, remove_volume=policy.remove_on_success)
                new_state = ContainerSessionState.DISPOSED
                action = "container_session_disposed"
            elif not success and not policy.retain_on_failure:
                self.container_sessions.cleanup(ref, remove_volume=True)
                new_state = ContainerSessionState.DISPOSED
                action = "container_session_disposed"
            else:
                self.container_sessions.stop(ref)
                new_state = ContainerSessionState.RETAINED
                action = "container_session_retained"
        except Exception as exc:
            warnings.append(
                f"container session cleanup: {type(exc).__name__}: {exc}")
            new_state = ContainerSessionState.FAILED
            action = "container_session_cleanup_failed"
        updated = replace(
            instance,
            state=instance.state,
            updated_at=time.time(),
            metadata={
                **dict(instance.metadata),
                "container_session": replace(
                    ref,
                    state=new_state,
                    last_seen_at=time.time(),
                    metadata={
                        **dict(ref.metadata),
                        "last_transition": action,
                        "success": success,
                    },
                ).to_dict(),
                "container_session_policy": policy.to_dict(),
            },
        )
        updater = getattr(self.provisioner, "update_metadata", None)
        if callable(updater):
            try:
                updated = await updater(
                    instance.instance_id,
                    {"container_session": updated.metadata["container_session"],
                     "container_session_policy": updated.metadata[
                         "container_session_policy"]},
                )
            except Exception as exc:
                warnings.append(
                    f"container session metadata update: "
                    f"{type(exc).__name__}: {exc}")
        await self.events.emit_async(
            environment_id=instance.instance_id,
            action=action,
            state=instance.state,
            phase=EnvironmentLifecyclePhase.DISPOSE,
            duration_ms=_elapsed_ms(started),
            task_id=lease.task_id,
            session_id=lease.session_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            detail={
                "container_name": ref.container_name,
                "workspace_volume": ref.workspace_volume,
                "state": new_state.value,
                "success": success,
                "warnings": list(warnings),
            },
        )
        return updated, warnings
    async def bind_environment(self, instance: EnvironmentInstance) -> None:
        if self.resources is None:
            return
        started = time.perf_counter()
        await self.resources.bind_environment(instance)
        await self.events.emit_async(
            environment_id=instance.instance_id,
            action="resource_bind",
            state=instance.state,
            phase=EnvironmentLifecyclePhase.BIND,
            duration_ms=_elapsed_ms(started),
            task_id=instance.task_id,
            session_id=instance.session_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            detail={"resources": list(self.resources.active_ids(
                instance.instance_id))},
        )
    async def close_environment_resources(
        self,
        instance_id: str,
        *,
        task_id: str = "",
        session_id: str = "",
        contract_digest: str = "",
        backend: str = "",
        state: str = "",
    ) -> tuple[str, ...]:
        if self.resources is None:
            return ()
        started = time.perf_counter()
        closed = await self.resources.close_environment(instance_id)
        errors = self.resources.last_errors
        if closed or errors:
            await self.events.emit_async(
                environment_id=instance_id,
                action="resource_cleanup",
                state=state,
                phase=EnvironmentLifecyclePhase.RESOURCE_CLEANUP,
                duration_ms=_elapsed_ms(started),
                task_id=task_id,
                session_id=session_id,
                contract_digest=contract_digest,
                backend=backend,
                detail={
                    "closed_resources": list(closed),
                    "errors": list(errors),
                },
            )
        return closed
    async def finish(
        self,
        lease: EnvironmentLease,
        *,
        success: bool,
        actor: str = "",
        cleanup_evidence: Optional[Mapping[str, object]] = None,
        capture_snapshot: Optional[bool] = None,
    ) -> EnvironmentCompletion:
        instance = self.provisioner.inspect(lease.instance.instance_id)
        artifacts: tuple[ArtifactRef, ...] = ()
        warnings: list[str] = []
        snapshot_id = ""
        snapshot_ref: Optional[EnvironmentSnapshotRef] = None
        workspace_manifest_id = ""
        workspace_manifest_path = ""
        workspace_verification: dict[str, object] = {}
        transfer_policy = self.artifact_policy
        if lease.contract.workspace.enabled:
            workspace_verify_started = time.perf_counter()
            manifest = build_task_workspace_manifest(
                Path(instance.workspace_root),
                lease.contract.workspace,
                task_id=lease.task_id or instance.task_id,
                session_id=lease.session_id or instance.session_id,
            )
            verification = verify_task_workspace(
                Path(instance.workspace_root),
                lease.contract.workspace,
                task_id=lease.task_id or instance.task_id,
                session_id=lease.session_id or instance.session_id,
            )
            workspace_manifest_id = manifest.workspace_id
            workspace_manifest_path = verification.manifest_path
            workspace_verification = verification.to_dict()
            await self.events.emit_async(
                environment_id=instance.instance_id,
                action="workspace_verification",
                state=instance.state,
                phase=EnvironmentLifecyclePhase.WORKSPACE_VERIFY,
                duration_ms=_elapsed_ms(workspace_verify_started),
                task_id=lease.task_id,
                session_id=lease.session_id,
                contract_digest=instance.contract_digest,
                backend=instance.backend,
                detail={
                    "allowed": verification.allowed,
                    "manifest_id": workspace_manifest_id,
                    "object_count": len(manifest.objects),
                    "errors": list(verification.errors),
                },
            )
            if not verification.allowed:
                await self.events.emit_async(
                    environment_id=instance.instance_id,
                    action="cleanup_blocked",
                    state=instance.state,
                    task_id=lease.task_id,
                    session_id=lease.session_id,
                    contract_digest=instance.contract_digest,
                    backend=instance.backend,
                    detail={
                        "error": "Task Workspace Manifest 验证失败",
                        "errors": list(verification.errors),
                    },
                )
                raise EnvironmentLifecycleError(
                    "Task Workspace Manifest 验证失败: "
                    + "; ".join(verification.errors))
            transfer_policy = replace(
                self.artifact_policy,
                source_directories=transfer_directories(
                    lease.contract.workspace),
                manifest_filename=lease.contract.workspace.manifest_filename,
            )
        try:
            transfer_started = time.perf_counter()
            artifacts = await self.artifact_transfer.transfer(
                instance,
                task_id=lease.task_id,
                session_id=lease.session_id,
                actor=actor,
                
                principal_id=str(
                    lease.metadata.get("principal_id") or ""),
                project_id=str(
                    lease.metadata.get("project_id") or ""),
                retention_class=str(
                    lease.metadata.get("retention") or "task"),
                workspace_id=str(
                    lease.metadata.get("workspace_id") or ""),
                workspace_generation=int(str(
                    lease.metadata.get("workspace_generation") or 0)),
                snapshot_id=str(
                    lease.metadata.get("base_snapshot_id") or ""),
                checkpoint_id=str(
                    lease.metadata.get("checkpoint_id") or ""),
                execution_epoch=int(str(
                    lease.metadata.get("execution_epoch") or 0)),
                fence_token=str(
                    lease.metadata.get("fence_token") or ""),
                policy=transfer_policy,
            )
            await self.events.emit_async(
                environment_id=instance.instance_id,
                action="artifact_transfer",
                state=instance.state,
                phase=EnvironmentLifecyclePhase.ARTIFACT_TRANSFER,
                duration_ms=_elapsed_ms(transfer_started),
                task_id=lease.task_id,
                session_id=lease.session_id,
                contract_digest=instance.contract_digest,
                backend=instance.backend,
                detail={"artifact_count": len(artifacts)},
            )
        except Exception as exc:
            if (
                lease.contract.cleanup.require_artifact_transfer
                or self.artifact_policy.required
            ):
                await self.events.emit_async(
                    environment_id=instance.instance_id,
                    action="cleanup_blocked",
                    state=instance.state,
                    task_id=lease.task_id,
                    session_id=lease.session_id,
                    contract_digest=instance.contract_digest,
                    backend=instance.backend,
                    detail={"error": f"{type(exc).__name__}: {exc}"},
                )
                raise
            warnings.append(str(exc))
        instance, container_warnings = await self._finish_container_session(
            lease, instance, success=success)
        warnings.extend(container_warnings)
        if capture_snapshot is None:
            persistence = lease.contract.persistence
            should_snapshot = (
                persistence.snapshot_on_complete
                if success else persistence.snapshot_on_failure
            )
        else:
            should_snapshot = capture_snapshot
        if should_snapshot:
            snapshot_started = time.perf_counter()
            snapshot = await self.provisioner.snapshot(
                instance.instance_id,
                purpose=(
                    "task_completion" if success else "task_failure"),
                created_by="environment.lifecycle",
            )
            snapshot_id = snapshot.snapshot_id
            snapshot_ref = snapshot
            await self.events.emit_async(
                environment_id=instance.instance_id,
                action="snapshot",
                state=instance.state,
                phase=EnvironmentLifecyclePhase.SNAPSHOT,
                duration_ms=_elapsed_ms(snapshot_started),
                task_id=lease.task_id,
                session_id=lease.session_id,
                contract_digest=instance.contract_digest,
                backend=instance.backend,
                detail={"snapshot_id": snapshot_id},
            )
        closed_resources = await self.close_environment_resources(
            instance.instance_id,
            task_id=lease.task_id,
            session_id=lease.session_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            state=EnvironmentState(instance.state).value,
        )
        cleanup_errors = (
            list(self.resources.last_errors)
            if self.resources is not None else []
        )
        cleanup = (
            lease.contract.cleanup.on_success
            if success else lease.contract.cleanup.on_failure
        )
        should_dispose = CleanupMode(cleanup) in {
            CleanupMode.IMMEDIATE,
            CleanupMode.ON_SUCCESS,
            CleanupMode.ON_TERMINAL,
        }
        disposed = False
        if should_dispose:
            dispose_started = time.perf_counter()
            disposed = await self.provisioner.dispose(instance.instance_id)
            await self.events.emit_async(
                environment_id=instance.instance_id,
                action="dispose",
                state="disposed",
                phase=EnvironmentLifecyclePhase.DISPOSE,
                duration_ms=_elapsed_ms(dispose_started),
                task_id=lease.task_id,
                session_id=lease.session_id,
                contract_digest=instance.contract_digest,
                backend=instance.backend,
                detail={"success": success},
            )
        secrets_revoked = self._revoke_credentials(instance.instance_id)
        network_rules_cleared = True
        if self.egress_proxy is not None:
            self.egress_proxy.revoke_environment(instance.instance_id)
            network_rules_cleared = True
        evidence = dict(cleanup_evidence or {})
        conformance = lease.metadata.get("isolation_conformance")
        isolation_attestation_digest = ""
        runtime_profile_digest = ""
        if isinstance(conformance, Mapping):
            attestation = conformance.get("isolation_attestation")
            isolation_manifest_value = conformance.get(
                "isolation_manifest")
            if isinstance(attestation, Mapping):
                isolation_attestation_digest = str(
                    attestation.get("digest") or "")
            if isinstance(isolation_manifest_value, Mapping):
                runtime_profile_digest = str(
                    isolation_manifest_value.get("digest") or "")
        workspace_manifest_valid = (
            bool(workspace_verification.get("allowed"))
            if lease.contract.workspace.enabled else True
        )
        return EnvironmentCompletion(
            lease_id=lease.lease_id,
            environment_id=instance.instance_id,
            success=success,
            disposed=disposed,
            artifacts=artifacts,
            snapshot_id=snapshot_id,
            snapshot_ref=snapshot_ref,
            warnings=tuple(warnings),
            workspace_manifest_id=workspace_manifest_id,
            workspace_manifest_path=workspace_manifest_path,
            workspace_verification=workspace_verification,
            cleanup_evidence={
                **evidence,
                "processes_closed": not cleanup_errors,
                "closed_resources": list(closed_resources),
                "secrets_revoked": secrets_revoked,
                "artifacts_transferred": True,
                "external_state_reset": bool(
                    evidence.get("external_state_reset", False)),
                "workspace_manifest_valid": workspace_manifest_valid,
                "readiness_passed": bool(
                    evidence.get("readiness_passed", False)),
                "mounts_unmounted": bool(
                    evidence.get("mounts_unmounted", True)),
                "network_rules_cleared": bool(
                    evidence.get(
                        "network_rules_cleared", network_rules_cleared)),
                "browser_state_cleared": bool(
                    evidence.get("browser_state_cleared", True)),
                "credentials_rebound": bool(
                    evidence.get("credentials_rebound", secrets_revoked)),
                "user_data_absent": bool(
                    evidence.get("user_data_absent", False)),
                "shared_cache_sanitized": bool(
                    evidence.get("shared_cache_sanitized", True)),
                "isolation_attestation_digest": (
                    isolation_attestation_digest),
                "runtime_profile_digest": runtime_profile_digest,
                "workspace_reset_digest": str(
                    evidence.get("workspace_reset_digest") or ""),
                "cleanup_errors": cleanup_errors,
            },
        )
    def _revoke_credentials(self, environment_id: str) -> bool:
        success = True
        revoke_environment = getattr(
            self.credential_broker, "revoke_environment", None)
        if callable(revoke_environment):
            try:
                revoke_environment(environment_id)
            except Exception:
                success = False
        revoke = getattr(self.credential_broker, "revoke_expired", None)
        if callable(revoke):
            try:
                revoke()
            except Exception:
                success = False
        return success

__all__ = [
    "EnvironmentLifecycleDriver",
    "EnvironmentLifecycleError",
]
