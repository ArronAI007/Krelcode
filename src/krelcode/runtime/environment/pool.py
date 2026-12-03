"""Environment pool with leases, reset/fork and idle reaping."""

from __future__ import annotations

import inspect
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol, Sequence, cast

from ...contracts.environment import (
    EnvironmentCreateRequest,
    EnvironmentInstance,
    EnvironmentRuntimePort,
    EnvironmentState,
    EnvironmentSnapshotRef,
)
from ...contracts.environment_models import EnvironmentContract
from ...contracts.environment_runtime import (
    EnvironmentLease,
    EnvironmentCompletion,
    EnvironmentLoadProfile,
    EnvironmentLifecyclePhase,
    EnvironmentPoolMetrics,
    ResetMode,
    SandboxBranch,
)
from ...contracts.environment_dependency import DependencyDelta
from ...contracts.environment_reuse import (
    EnvironmentCleanupCertificate,
    EnvironmentReuseTicket,
)
from ...contracts.environment_reuse_policy import (
    EnvironmentReuseDecision,
    EnvironmentReusePolicy,
    EnvironmentReuseRisk,
)
from ...contracts.environment_template import (
    EnvironmentTemplateManifest,
    EnvironmentTemplateStatus,
)
from ...contracts.capacity import PrewarmPoolSpec
from ...contracts.workspace_runtime import ProjectWorkspaceStorePort
from .lifecycle import EnvironmentLifecycleDriver


class ForkingEnvironmentPort(Protocol):
    async def fork(
        self, instance_id: str, *, count: int = 1
    ) -> tuple[EnvironmentInstance, ...]: ...

    async def reset(
        self,
        instance_id: str,
        snapshot: object | None = None,
    ) -> EnvironmentInstance: ...


@dataclass
class _IdleEnvironment:
    instance: EnvironmentInstance
    contract: EnvironmentContract
    expires_at: float
    workspace_id: str = ""
    template_id: str = ""
    template_version: str = ""
    template_digest: str = ""
    dependency_lock_digest: str = ""
    base_snapshot_id: str = ""
    base_snapshot_digest: str = ""
    external_state_policy_digest: str = ""
    readiness_probe_version: str = ""
    reset_generation: int = 0
    cleanup_certificate: EnvironmentCleanupCertificate | None = None


@dataclass
class _WarmEnvironment:
    instance: EnvironmentInstance
    contract: EnvironmentContract
    expires_at: float
    template_id: str
    template_version: str
    template_digest: str
    contract_digest: str


class EnvironmentPool:
    def __init__(
        self,
        provisioner: EnvironmentRuntimePort,
        lifecycle: EnvironmentLifecycleDriver,
        *,
        max_idle_per_contract: int = 2,
        idle_ttl_seconds: float = 300.0,
        workspace_store: ProjectWorkspaceStorePort | None = None,
        require_workspace_ownership: bool = False,
        dependency_delta_store: object | None = None,
        workspace_metrics_store: object | None = None,
        reuse_policy: EnvironmentReusePolicy | None = None,
    ) -> None:
        self.provisioner = provisioner
        self.lifecycle = lifecycle
        self.max_idle_per_contract = max(0, int(max_idle_per_contract))
        self.idle_ttl_seconds = max(1.0, float(idle_ttl_seconds))
        self.workspace_store = workspace_store
        self.require_workspace_ownership = bool(require_workspace_ownership)
        self.dependency_delta_store = dependency_delta_store
        self.workspace_metrics_store = workspace_metrics_store
        self.reuse_policy = reuse_policy or EnvironmentReusePolicy()
        self._idle: dict[str, list[_IdleEnvironment]] = {}
        self._warm: dict[str, list[_WarmEnvironment]] = {}
        self._prewarm_specs: dict[str, PrewarmPoolSpec] = {}
        self._prewarm_templates: dict[str, EnvironmentTemplateManifest] = {}
        self._leases: dict[str, EnvironmentLease] = {}
        self._branches: dict[str, SandboxBranch] = {}
        self._cold_start_ms: dict[str, int] = {}
        self._creating = 0
        self._metrics = {
            "acquire_count": 0,
            "reuse_hits": 0,
            "cold_starts": 0,
            "resets": 0,
            "forks": 0,
            "released": 0,
            "disposed": 0,
            "acquire_ms_total": 0,
            "reset_ms_total": 0,
            "release_ms_total": 0,
            "snapshots_created": 0,
            "snapshots_deleted": 0,
            "snapshot_bytes_created": 0,
            "fork_validation_failures": 0,
            "fork_ms_total": 0,
            "reuse_attempts": 0,
            "reuse_rejected_ownership": 0,
            "reuse_rejected_cleanup": 0,
            "reuse_rejected_snapshot_mismatch": 0,
            "reuse_rejected_template_mismatch": 0,
            "contaminated_reuse_incidents": 0,
            "cleanup_failures": 0,
            "reset_failures": 0,
            "preparation_saved_ms_total": 0,
            "snapshot_restore_ms_total": 0,
            "dependency_install_time_saved_ms": 0,
            "cleanup_cost_ms_total": 0,
            "contamination_cost_ms_total": 0,
            "prewarm_created": 0,
            "prewarm_hits": 0,
            "prewarm_failures": 0,
            "prewarm_expired": 0,
        }

    async def acquire(
        self,
        contract: EnvironmentContract,
        *,
        task_id: str = "",
        session_id: str = "",
        restore_snapshot: EnvironmentSnapshotRef | None = None,
        load_profile: EnvironmentLoadProfile | str = (
            EnvironmentLoadProfile.TOOL_EXECUTION),
        workspace_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> EnvironmentLease:
        if self.require_workspace_ownership and not workspace_id:
            raise ValueError(
                "生产 Environment Pool 禁止使用空 workspace_id 复用环境")
        started = time.monotonic()
        profile = EnvironmentLoadProfile(load_profile)
        lease_metadata = dict(metadata or {})
        reusable: EnvironmentInstance | None = None
        if self.require_workspace_ownership:
            allowed, reason = self._verify_workspace_scope(
                workspace_id,
                tenant_id=str(lease_metadata.get("tenant_id") or ""),
                principal_id=str(
                    lease_metadata.get("principal_id") or ""),
                project_id=str(lease_metadata.get("project_id") or ""),
            )
            if not allowed:
                self._metrics["reuse_rejected_ownership"] += 1
                raise PermissionError(reason)
        template_id = str(lease_metadata.get("template_id") or "")
        template_version = str(
            lease_metadata.get("template_version") or "")
        template_digest = str(
            lease_metadata.get("template_digest") or "")
        request_reuse_allowed = self._request_reuse_allowed(
            contract, lease_metadata)
        warm = (
            await self._pop_warm(
                template_id=template_id,
                template_version=template_version,
                template_digest=template_digest,
            )
            if request_reuse_allowed else None
        )
        idle = (
            _IdleEnvironment(
                instance=warm.instance,
                contract=warm.contract,
                expires_at=warm.expires_at,
                workspace_id=workspace_id,
                template_id=warm.template_id,
                template_version=warm.template_version,
                template_digest=warm.template_digest,
            )
            if warm is not None
            else await self._pop_idle(
                contract.digest,
                workspace_id=workspace_id,
                template_id=template_id,
                template_version=template_version,
                template_digest=template_digest,
                base_snapshot_id=str(
                    lease_metadata.get("base_snapshot_id") or ""),
                base_snapshot_digest=str(
                    lease_metadata.get("base_snapshot_digest") or ""),
                external_state_policy_digest=str(
                    lease_metadata.get(
                        "external_state_policy_digest") or ""),
                readiness_probe_version=str(
                    lease_metadata.get("readiness_probe_version") or ""),
            ) if request_reuse_allowed else None
        )
        if idle is not None:
            reusable = idle.instance
            reusable = replace(
                reusable,
                task_id=task_id,
                session_id=session_id,
            )
            lease_metadata = {
                **lease_metadata,
                "template_id": (
                    idle.template_id
                    or str(lease_metadata.get("template_id") or "")),
                "template_version": (
                    idle.template_version
                    or str(lease_metadata.get("template_version") or "")),
                "template_digest": (
                    idle.template_digest
                    or str(lease_metadata.get("template_digest") or "")),
                "dependency_lock_digest": (
                    idle.dependency_lock_digest
                    or str(lease_metadata.get(
                        "dependency_lock_digest") or "")),
                "base_snapshot_id": (
                    idle.base_snapshot_id
                    or str(lease_metadata.get("base_snapshot_id") or "")),
                "base_snapshot_digest": (
                    idle.base_snapshot_digest
                    or str(lease_metadata.get(
                        "base_snapshot_digest") or "")),
                "external_state_policy_digest": (
                    idle.external_state_policy_digest
                    or str(lease_metadata.get(
                        "external_state_policy_digest") or "")),
                "readiness_probe_version": (
                    idle.readiness_probe_version
                    or str(lease_metadata.get(
                        "readiness_probe_version") or "")),
                "reset_generation": idle.reset_generation,
                "cleanup_certificate": (
                    idle.cleanup_certificate.to_dict()
                    if idle.cleanup_certificate is not None else {}),
                "prewarmed": warm is not None,
            }
            try:
                if profile is EnvironmentLoadProfile.EVALUATION_TRIAL and (
                    restore_snapshot is None
                ):
                    await self._dispose(reusable)
                    reusable = None
                    self._creating += 1
                    try:
                        lease = await self.lifecycle.start(
                            contract,
                            task_id=task_id,
                            session_id=session_id,
                            load_profile=profile,
                            restore_snapshot=None,
                            metadata=lease_metadata,
                        )
                    finally:
                        self._creating = max(0, self._creating - 1)
                    lease = replace(
                        lease,
                        metadata={
                            **dict(lease.metadata),
                            "pool_reuse": False,
                            **lease_metadata,
                        },
                    )
                    self._metrics["cold_starts"] += 1
                    self._cold_start_ms[contract.digest] = _elapsed_ms(
                        started)
                else:
                    lease = EnvironmentLease(
                        lease_id="",
                        task_id=task_id,
                        session_id=session_id,
                        contract=contract,
                        instance=reusable,
                        deployment_mode=profile,
                        metadata={
                            **lease_metadata,
                            "pool_reuse": True,
                        },
                    )
                    if restore_snapshot is not None:
                        restore_started = time.monotonic()
                        try:
                            requested_reset_mode = lease_metadata.get(
                                "reset_mode")
                            reset_mode = (
                                requested_reset_mode
                                if isinstance(
                                    requested_reset_mode, ResetMode)
                                else ResetMode(str(
                                    requested_reset_mode
                                    or ResetMode.SNAPSHOT_RESTORE.value))
                            )
                            reset_instance = await self.reset(
                                lease,
                                mode=reset_mode,
                                snapshot=restore_snapshot,
                            )
                            lease = replace(
                                lease,
                                instance=reset_instance,
                                metadata={
                                    **dict(lease.metadata),
                                    **{
                                        key: reset_instance.metadata[key]
                                        for key in (
                                            "reset_generation",
                                            "base_snapshot_id",
                                            "base_snapshot_digest",
                                        )
                                        if key in reset_instance.metadata
                                    },
                                },
                            )
                        except Exception:
                            self._metrics["reset_failures"] += 1
                            self._metrics["contaminated_reuse_incidents"] += 1
                            raise
                        self._metrics["snapshot_restore_ms_total"] += (
                            _elapsed_ms(restore_started))
                    else:
                        await self.lifecycle.bind_environment(reusable)
                    self._metrics["reuse_hits"] += 1
                    if warm is not None:
                        self._metrics["prewarm_hits"] += 1
                    self._metrics["preparation_saved_ms_total"] += (
                        self._cold_start_ms.get(contract.digest, 0))
            except Exception:
                if reusable is not None:
                    await self._dispose(reusable)
                raise
        else:
            self._creating += 1
            try:
                lease = await self.lifecycle.start(
                    contract,
                    task_id=task_id,
                    session_id=session_id,
                    load_profile=load_profile,
                    restore_snapshot=restore_snapshot,
                    metadata=lease_metadata,
                )
            finally:
                self._creating = max(0, self._creating - 1)
            lease = replace(
                lease,
                metadata={
                    **dict(lease.metadata),
                    **lease_metadata,
                    "pool_reuse": False,
                },
            )
            self._metrics["cold_starts"] += 1
            self._cold_start_ms[contract.digest] = _elapsed_ms(started)
        self._metrics["acquire_count"] += 1
        acquire_ms = _elapsed_ms(started)
        self._metrics["acquire_ms_total"] += acquire_ms
        self._leases[lease.lease_id] = lease
        await self.lifecycle.events.emit_async(
            environment_id=lease.instance.instance_id,
            action="pool_acquire",
            state=lease.instance.state,
            phase=EnvironmentLifecyclePhase.ACQUIRE,
            duration_ms=acquire_ms,
            task_id=task_id,
            session_id=session_id,
            contract_digest=lease.instance.contract_digest,
            backend=lease.instance.backend,
            detail={
                "pool_reuse": bool(
                    lease.metadata.get("pool_reuse", False)),
                "cold_start": not bool(
                    lease.metadata.get("pool_reuse", False)),
            },
        )
        return lease

    async def acquire_template(
        self,
        template: EnvironmentTemplateManifest,
        ticket: EnvironmentReuseTicket,
        *,
        restore_snapshot: EnvironmentSnapshotRef | None = None,
        load_profile: EnvironmentLoadProfile | str = (
            EnvironmentLoadProfile.EVALUATION_TRIAL),
    ) -> EnvironmentLease:
        self._metrics["reuse_attempts"] += 1
        if template.status is not EnvironmentTemplateStatus.PUBLISHED:
            self._metrics["reuse_rejected_template_mismatch"] += 1
            raise ValueError("只能从已发布 Environment Template 获取环境")
        if ticket.expired:
            self._metrics["reuse_rejected_ownership"] += 1
            raise ValueError("EnvironmentReuseTicket 已过期")
        if (
            ticket.template_id != template.template_id
            or ticket.template_version != template.version
            or ticket.template_digest != template.digest
            or ticket.contract_digest != template.contract.digest
        ):
            self._metrics["reuse_rejected_snapshot_mismatch"] += 1
            raise ValueError("ReuseTicket 与 Environment Template 不一致")
        if (
            ticket.base_snapshot_digest
            and restore_snapshot is not None
            and ticket.base_snapshot_digest
            != restore_snapshot.workspace_digest
        ):
            self._metrics["reuse_rejected_snapshot_mismatch"] += 1
            raise ValueError("ReuseTicket Base Snapshot Digest 不一致")
        if (
            ticket.base_snapshot_id
            and restore_snapshot is not None
            and ticket.base_snapshot_id != restore_snapshot.snapshot_id
        ):
            self._metrics["reuse_rejected_snapshot_mismatch"] += 1
            raise ValueError("ReuseTicket Base Snapshot ID 不一致")
        if (
            ticket.readiness_probe_version
            and ticket.readiness_probe_version
            != template.readiness_probe_version
        ):
            self._metrics["reuse_rejected_cleanup"] += 1
            raise ValueError("ReuseTicket Readiness Probe 版本不一致")
        allowed, reason = self._verify_workspace_ownership(ticket)
        if not allowed:
            self._metrics["reuse_rejected_ownership"] += 1
            raise PermissionError(reason)
        metadata = {
            **dict(ticket.metadata),
            "workspace_id": ticket.workspace_id,
            "task_id": ticket.task_id,
            "rollout_id": ticket.rollout_id,
            "tenant_id": ticket.tenant_id,
            "principal_id": ticket.principal_id,
            "project_id": ticket.project_id,
            "template_id": template.template_id,
            "template_version": template.version,
            "template_digest": template.digest,
            "dependency_lock_digest": template.dependency_lock_digest,
            "base_snapshot_id": ticket.base_snapshot_id,
            "base_snapshot_digest": ticket.base_snapshot_digest,
            "reset_mode": ResetMode(ticket.reset_mode).value,
            "reset_generation": ticket.reset_generation,
            "external_state_policy_digest": (
                ticket.external_state_policy_digest),
            "readiness_probe_version": ticket.readiness_probe_version,
            "reuse_ticket": ticket.to_dict(),
        }
        lease = await self.acquire(
            template.contract,
            task_id=ticket.task_id,
            session_id=ticket.rollout_id or ticket.task_id,
            restore_snapshot=restore_snapshot,
            load_profile=load_profile,
            workspace_id=ticket.workspace_id,
            metadata=metadata,
        )
        updater = getattr(self.provisioner, "update_metadata", None)
        if callable(updater):
            effective_generation = int(str(
                lease.metadata.get(
                    "reset_generation", ticket.reset_generation) or 0))
            instance = await updater(
                lease.instance.instance_id,
                {
                    **metadata,
                    "reset_generation": effective_generation,
                },
            )
            lease = replace(
                lease,
                instance=instance,
                metadata={
                    **dict(lease.metadata),
                    "reset_generation": effective_generation,
                },
            )
        metadata = {
            **metadata,
            "reset_generation": int(str(
                lease.metadata.get(
                    "reset_generation", ticket.reset_generation) or 0)),
            "base_snapshot_id": str(
                lease.metadata.get("base_snapshot_id") or ""),
            "base_snapshot_digest": str(
                lease.metadata.get("base_snapshot_digest") or ""),
        }
        return replace(
            lease,
            metadata={
                **dict(lease.metadata),
                **metadata,
            },
        )

    async def snapshot(
        self,
        lease: EnvironmentLease,
        *,
        purpose: str = "",
        created_by: str = "",
        dependency_lock_digest: str = "",
        external_state: Mapping[str, object] | None = None,
    ) -> EnvironmentSnapshotRef:
        snapshotter = getattr(self.provisioner, "snapshot", None)
        if not callable(snapshotter):
            raise RuntimeError("当前 Environment 后端不支持 Snapshot")
        snapshot = await snapshotter(
            lease.instance.instance_id,
            purpose=purpose,
            created_by=created_by,
            dependency_lock_digest=dependency_lock_digest,
            external_state=external_state,
        )
        self._metrics["snapshots_created"] += 1
        self._metrics["snapshot_bytes_created"] += snapshot.size_bytes
        return cast(EnvironmentSnapshotRef, snapshot)

    async def release(
        self,
        lease: EnvironmentLease,
        *,
        success: bool,
        actor: str = "",
        keep_for_reuse: bool = False,
        cleanup_evidence: Mapping[str, object] | None = None,
        dependency_delta: DependencyDelta | None = None,
        reset_snapshot: EnvironmentSnapshotRef | None = None,
        reset_mode: ResetMode | str = ResetMode.SNAPSHOT_RESTORE,
        capture_snapshot: bool | None = None,
    ) -> EnvironmentCompletion:
        started = time.monotonic()
        self._leases.pop(lease.lease_id, None)
        evidence = dict(cleanup_evidence or {})
        completion = await self.lifecycle.finish(
            lease,
            success=success,
            actor=actor,
            cleanup_evidence=evidence,
            capture_snapshot=capture_snapshot,
        )
        reuse_decision = self._reuse_decision(
            lease,
            completion.cleanup_evidence,
            requested=bool(keep_for_reuse),
        )
        keep_for_reuse = bool(keep_for_reuse and reuse_decision.allowed)
        completion = replace(
            completion,
            cleanup_evidence={
                **dict(completion.cleanup_evidence),
                "reuse_decision": reuse_decision.to_dict(),
            },
        )
        if dependency_delta is not None and self.dependency_delta_store is not None:
            record = getattr(self.dependency_delta_store, "record", None)
            if callable(record):
                try:
                    record(dependency_delta)
                except Exception as exc:
                    completion = replace(
                        completion,
                        warnings=(
                            *completion.warnings,
                            "dependency delta persistence failed: "
                            f"{type(exc).__name__}: {exc}",
                        ),
                    )
        if completion.snapshot_ref is not None:
            self._metrics["snapshots_created"] += 1
            self._metrics["snapshot_bytes_created"] += (
                completion.snapshot_ref.size_bytes)
        if (
            keep_for_reuse
            and not completion.disposed
            and reset_snapshot is not None
        ):
            reset_started = time.monotonic()
            try:
                reset_instance = await self.reset(
                    lease,
                    mode=reset_mode,
                    snapshot=reset_snapshot,
                    expected_workspace_digest=(
                        reset_snapshot.workspace_digest),
                )
            except Exception as exc:
                elapsed = _elapsed_ms(reset_started)
                self._metrics["reset_failures"] += 1
                self._metrics["cleanup_failures"] += 1
                self._metrics["contamination_cost_ms_total"] += elapsed
                await self._dispose(lease.instance)
                completion = replace(
                    completion,
                    disposed=True,
                    warnings=(
                        *completion.warnings,
                        f"environment reset failed: "
                        f"{type(exc).__name__}: {exc}",
                    ),
                    cleanup_evidence={
                        **dict(completion.cleanup_evidence),
                        "cleanup_errors": [
                            *_string_tuple(
                                evidence.get("cleanup_errors")),
                            f"reset_failed: {type(exc).__name__}: {exc}",
                        ],
                    },
                )
            else:
                reset_digest = ""
                digestter = getattr(
                    self.provisioner, "workspace_digest", None)
                if callable(digestter):
                    reset_digest = str(await digestter(
                        reset_instance.instance_id))
                reset_metadata = {
                    key: reset_instance.metadata[key]
                    for key in (
                        "reset_generation",
                        "base_snapshot_id",
                        "base_snapshot_digest",
                    )
                    if key in reset_instance.metadata
                }
                lease = replace(
                    lease,
                    instance=reset_instance,
                    metadata={
                        **dict(lease.metadata),
                        **reset_metadata,
                    },
                )
                self._metrics["snapshot_restore_ms_total"] += (
                    _elapsed_ms(reset_started))
                completion = replace(
                    completion,
                    cleanup_evidence={
                        **dict(completion.cleanup_evidence),
                        "workspace_reset_digest": reset_digest,
                        "readiness_passed": bool(
                            evidence.get("readiness_passed", False)),
                        "external_state_reset": bool(
                            evidence.get("external_state_reset", False)),
                        "mounts_unmounted": bool(
                            evidence.get("mounts_unmounted", True)),
                        "user_data_absent": bool(
                            evidence.get("user_data_absent", True)),
                        "browser_state_cleared": bool(
                            evidence.get("browser_state_cleared", True)),
                        "shared_cache_sanitized": bool(
                            evidence.get("shared_cache_sanitized", True)),
                        **reset_metadata,
                    },
                )
        self._metrics["released"] += 1
        release_ms = _elapsed_ms(started)
        self._metrics["release_ms_total"] += release_ms
        await self.lifecycle.events.emit_async(
            environment_id=lease.instance.instance_id,
            action="pool_release",
            state="disposed" if completion.disposed else "ready",
            phase=EnvironmentLifecyclePhase.RELEASE,
            duration_ms=release_ms,
            task_id=lease.task_id,
            session_id=lease.session_id,
            contract_digest=lease.instance.contract_digest,
            backend=lease.instance.backend,
            detail={
                "success": success,
                "disposed": completion.disposed,
                "keep_for_reuse": bool(keep_for_reuse),
                "reuse_decision": reuse_decision.to_dict(),
            },
        )
        if completion.disposed:
            return completion
        instance = self.provisioner.inspect(lease.instance.instance_id)
        if keep_for_reuse and self.max_idle_per_contract:
            bucket = self._idle.setdefault(lease.contract.digest, [])
            evidence = dict(completion.cleanup_evidence)
            certificate = (
                EnvironmentCleanupCertificate(
                    certificate_id="",
                    environment_id=instance.instance_id,
                    template_id=str(
                        lease.metadata.get("template_id") or ""),
                    template_version=str(
                        lease.metadata.get("template_version") or ""),
                    template_digest=str(
                        lease.metadata.get("template_digest") or ""),
                    workspace_id=str(
                        lease.metadata.get("workspace_id") or ""),
                    task_id=lease.task_id,
                    workspace_reset_digest=str(
                        evidence.get("workspace_reset_digest") or ""),
                    dependency_lock_digest=str(
                        lease.metadata.get(
                            "dependency_lock_digest") or ""),
                    base_snapshot_id=str(
                        lease.metadata.get("base_snapshot_id") or ""),
                    base_snapshot_digest=str(
                        lease.metadata.get("base_snapshot_digest") or ""),
                    reset_generation=int(
                        str(lease.metadata.get("reset_generation") or 0)),
                    processes_closed=bool(
                        evidence.get("processes_closed", False)),
                    secrets_revoked=bool(
                        evidence.get("secrets_revoked", False)),
                    artifacts_transferred=bool(
                        evidence.get("artifacts_transferred", False)),
                    external_state_reset=bool(
                        evidence.get("external_state_reset", False)),
                    workspace_manifest_valid=bool(
                        evidence.get("workspace_manifest_valid", False)),
                    readiness_passed=bool(
                        evidence.get("readiness_passed", False)),
                    mounts_unmounted=bool(
                        evidence.get("mounts_unmounted", False)),
                    network_rules_cleared=bool(
                        evidence.get("network_rules_cleared", False)),
                    browser_state_cleared=bool(
                        evidence.get("browser_state_cleared", False)),
                    credentials_rebound=bool(
                        evidence.get("credentials_rebound", False)),
                    user_data_absent=bool(
                        evidence.get("user_data_absent", False)),
                    shared_cache_sanitized=bool(
                        evidence.get("shared_cache_sanitized", False)),
                    isolation_attestation_digest=str(
                        evidence.get(
                            "isolation_attestation_digest") or ""),
                    runtime_profile_digest=str(
                        evidence.get("runtime_profile_digest") or ""),
                    unconfirmed_side_effects=tuple(
                        _string_tuple(
                            evidence.get("unconfirmed_side_effects"))),
                    cleanup_errors=tuple(
                        _string_tuple(evidence.get("cleanup_errors"))),
                    expires_at=time.time() + self.idle_ttl_seconds,
                    metadata={
                        **evidence,
                        "success": success,
                        "external_state_policy_digest": str(
                            lease.metadata.get(
                                "external_state_policy_digest") or ""),
                        "readiness_probe_version": str(
                            lease.metadata.get(
                                "readiness_probe_version") or ""),
                    },
                )
                if self.require_workspace_ownership else None
            )
            if certificate is not None and not certificate.reusable:
                self._metrics["cleanup_failures"] += 1
                await self._dispose(instance)
                return replace(
                    completion,
                    disposed=True,
                    cleanup_evidence={
                        **evidence,
                        "cleanup_certificate": certificate.to_dict(),
                    },
                )
            if certificate is not None:
                updater = getattr(
                    self.provisioner, "update_metadata", None)
                try:
                    if callable(updater):
                        instance = await updater(
                            instance.instance_id,
                            {"cleanup_certificate": certificate.to_dict()},
                        )
                except Exception as exc:
                    self._metrics["cleanup_failures"] += 1
                    await self._dispose(instance)
                    return replace(
                        completion,
                        disposed=True,
                        warnings=(
                            *completion.warnings,
                            "cleanup certificate persistence failed: "
                            f"{type(exc).__name__}: {exc}",
                        ),
                        cleanup_evidence={
                            **evidence,
                            "cleanup_certificate": certificate.to_dict(),
                            "cleanup_errors": [
                                *_string_tuple(
                                    evidence.get("cleanup_errors")),
                                f"certificate_persist_failed: "
                                f"{type(exc).__name__}: {exc}",
                            ],
                        },
                    )
                completion = replace(
                    completion,
                    cleanup_evidence={
                        **evidence,
                        "cleanup_certificate": certificate.to_dict(),
                    },
                )
            bucket.append(_IdleEnvironment(
                instance=instance,
                contract=lease.contract,
                expires_at=time.time() + self.idle_ttl_seconds,
                workspace_id=str(lease.metadata.get("workspace_id") or ""),
                template_id=str(lease.metadata.get("template_id") or ""),
                template_version=str(
                    lease.metadata.get("template_version") or ""),
                template_digest=str(
                    lease.metadata.get("template_digest") or ""),
                dependency_lock_digest=str(
                    lease.metadata.get("dependency_lock_digest") or ""),
                base_snapshot_id=str(
                    lease.metadata.get("base_snapshot_id") or ""),
                base_snapshot_digest=str(
                    lease.metadata.get("base_snapshot_digest") or ""),
                external_state_policy_digest=str(
                    lease.metadata.get(
                        "external_state_policy_digest") or ""),
                readiness_probe_version=str(
                    lease.metadata.get(
                        "readiness_probe_version") or ""),
                reset_generation=int(
                    str(lease.metadata.get("reset_generation") or 0)),
                cleanup_certificate=certificate,
            ))
            if dependency_delta is not None and dependency_delta.success:
                self._metrics["dependency_install_time_saved_ms"] += (
                    dependency_delta.install_duration_ms)
            self._metrics["cleanup_cost_ms_total"] += _elapsed_ms(started)
            if len(bucket) > self.max_idle_per_contract:
                removed = bucket.pop(0)
                await self._dispose(removed.instance)
        else:
            disposed = await self._dispose(instance)
            completion = replace(completion, disposed=disposed)
        return completion

    async def reset(
        self,
        lease: EnvironmentLease,
        *,
        mode: ResetMode | str = ResetMode.SNAPSHOT_RESTORE,
        snapshot: object | None = None,
        expected_workspace_digest: str = "",
    ) -> EnvironmentInstance:
        started = time.monotonic()
        resolved = ResetMode(mode)
        if resolved is ResetMode.RECREATE:
            await self._dispose(lease.instance)
            previous_environment_id = lease.instance.instance_id
            replacement = await self.lifecycle.start(
                lease.contract,
                task_id=lease.task_id,
                session_id=lease.session_id,
                deployment_mode=lease.deployment_strategy,
                load_profile=lease.deployment_mode,
                metadata=lease.metadata,
            )
            instance = replacement.instance
            credential_broker = self.lifecycle.credential_broker
            rebind = getattr(
                credential_broker, "rebind_environment", None)
            if callable(rebind):
                rebind(previous_environment_id, instance.instance_id)
        elif resolved is ResetMode.SCRIPTED:
            resetter = getattr(self.provisioner, "scripted_reset", None)
            if not callable(resetter):
                raise RuntimeError("当前 Environment 后端不支持 Scripted Reset")
            instance = cast(
                EnvironmentInstance,
                await resetter(lease.instance.instance_id),
            )
        else:
            resetter = getattr(self.provisioner, "reset", None)
            if not callable(resetter):
                raise RuntimeError("当前 Environment 后端不支持 Snapshot Reset")
            instance = cast(
                EnvironmentInstance,
                await resetter(lease.instance.instance_id, snapshot),
            )
        if (
            expected_workspace_digest
            and instance.metadata.get("workspace_digest")
            != expected_workspace_digest
        ):
            digestter = getattr(self.provisioner, "workspace_digest", None)
            if callable(digestter):
                actual = str(await digestter(instance.instance_id))
                if actual != expected_workspace_digest:
                    raise RuntimeError("Reset 后 Workspace Digest 校验失败")
        generation = max(
            int(str(lease.metadata.get("reset_generation") or 0)),
            int(str(lease.instance.metadata.get("reset_generation") or 0)),
        ) + 1
        metadata_updates: dict[str, object] = {
            "reset_generation": generation,
            "last_reset_mode": resolved.value,
        }
        if isinstance(snapshot, EnvironmentSnapshotRef):
            metadata_updates.update({
                "base_snapshot_id": snapshot.snapshot_id,
                "base_snapshot_digest": snapshot.workspace_digest,
            })
        updater = getattr(self.provisioner, "update_metadata", None)
        if callable(updater):
            instance = cast(
                EnvironmentInstance,
                await updater(instance.instance_id, metadata_updates),
            )
        else:
            instance = replace(
                instance,
                metadata={
                    **dict(instance.metadata),
                    **metadata_updates,
                },
            )
        await self.lifecycle.bind_environment(instance)
        reset_lease = EnvironmentLease(
            lease_id=lease.lease_id,
            task_id=lease.task_id,
            session_id=lease.session_id,
            contract=lease.contract,
            instance=instance,
            deployment_mode=lease.deployment_mode,
            deployment_strategy=lease.deployment_strategy,
            acquired_at=lease.acquired_at,
            expires_at=lease.expires_at,
            metadata={
                **dict(lease.metadata),
                **metadata_updates,
            },
        )
        self._leases[lease.lease_id] = reset_lease
        reset_ms = _elapsed_ms(started)
        await self.lifecycle.events.emit_async(
            environment_id=instance.instance_id,
            action="reset",
            state=instance.state,
            phase=EnvironmentLifecyclePhase.RESET,
            duration_ms=reset_ms,
            task_id=lease.task_id,
            session_id=lease.session_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            detail={
                "mode": resolved.value,
                "reset_generation": generation,
                "base_snapshot_id": str(
                    metadata_updates.get("base_snapshot_id") or ""),
                "base_snapshot_digest": str(
                    metadata_updates.get("base_snapshot_digest") or ""),
                "template_id": str(
                    lease.metadata.get("template_id") or ""),
                "template_version": str(
                    lease.metadata.get("template_version") or ""),
                "template_digest": str(
                    lease.metadata.get("template_digest") or ""),
            },
        )
        self._metrics["resets"] += 1
        self._metrics["reset_ms_total"] += reset_ms
        return instance

    async def fork(
        self,
        lease: EnvironmentLease,
        *,
        count: int = 1,
        rollout_ids: Sequence[str] = (),
        trace_ids: Sequence[str] = (),
        branch_ids: Sequence[str] = (),
        task_ids: Sequence[str] = (),
        session_ids: Sequence[str] = (),
        branch_validator: Optional[
            Callable[[EnvironmentLease], object]] = None,
    ) -> tuple[EnvironmentLease, ...]:
        started = time.monotonic()
        forker = getattr(self.provisioner, "fork", None)
        if not callable(forker):
            raise RuntimeError("当前 Environment 后端不支持 Fork")
        snapshotter = getattr(self.provisioner, "snapshot", None)
        parent_snapshot_id = ""
        parent_snapshot = None
        if callable(snapshotter):
            parent_snapshot = await snapshotter(
                lease.instance.instance_id,
                purpose="fork_parent",
                created_by="environment-pool",
            )
            parent_snapshot_id = parent_snapshot.snapshot_id
            self._metrics["snapshots_created"] += 1
            self._metrics["snapshot_bytes_created"] += (
                parent_snapshot.size_bytes)
        branch_metadata: list[dict[str, object]] = []
        for index in range(max(1, min(int(count), 100))):
            branch_id = _at(
                branch_ids, index,
                f"branch-{lease.instance.instance_id}-{index + 1}",
            )
            task_id = _at(
                task_ids, index, f"{lease.task_id or lease.instance.instance_id}"
                f":branch:{index + 1}")
            branch_metadata.append({
                "branch_id": branch_id,
                "parent_environment_id": lease.instance.instance_id,
                "parent_snapshot_id": parent_snapshot_id,
                "rollout_id": _at(rollout_ids, index, ""),
                "trace_id": _at(trace_ids, index, ""),
                "task_id": task_id,
                "session_id": _at(session_ids, index, lease.session_id),
            })
        try:
            instances = await forker(
                lease.instance.instance_id,
                count=count,
                branch_metadata=tuple(branch_metadata),
                parent_snapshot=parent_snapshot,
            )
        except TypeError:
            instances = await forker(lease.instance.instance_id, count=count)
        self._metrics["forks"] += len(instances)
        output: list[EnvironmentLease] = []
        for index, instance in enumerate(instances):
            branch_started = time.monotonic()
            meta = branch_metadata[index] if index < len(branch_metadata) else {}
            try:
                await self.lifecycle.bind_environment(instance)
            except Exception:
                await self._dispose(instance)
                raise
            child = EnvironmentLease(
                lease_id="",
                task_id=str(meta.get("task_id") or lease.task_id),
                session_id=str(meta.get("session_id") or lease.session_id),
                contract=lease.contract,
                instance=instance,
                deployment_mode=lease.deployment_mode,
                deployment_strategy=lease.deployment_strategy,
                metadata={
                    **dict(instance.metadata),
                    **meta,
                    "sandbox_branch": True,
                },
            )
            validation_passed = await _branch_validation_passed(
                child, branch_validator)
            if not validation_passed:
                self._metrics["fork_validation_failures"] += 1
                await self._dispose(instance)
                raise RuntimeError(
                    f"Fork 分支校验失败: {child.metadata.get('branch_id')}")
            branch = SandboxBranch(
                branch_id=str(meta.get("branch_id") or ""),
                parent_environment_id=lease.instance.instance_id,
                parent_snapshot_id=parent_snapshot_id,
                environment_id=instance.instance_id,
                contract_digest=instance.contract_digest,
                workspace_root=instance.workspace_root,
                rollout_id=str(meta.get("rollout_id") or ""),
                trace_id=str(meta.get("trace_id") or ""),
                task_id=child.task_id,
                session_id=child.session_id,
                validation_passed=True,
                metadata={
                    "parent_lease_id": lease.lease_id,
                    "fork_index": index,
                },
            )
            self._branches[branch.branch_id] = branch
            self._leases[child.lease_id] = child
            await self.lifecycle.events.emit_async(
                environment_id=instance.instance_id,
                action="fork",
                state=instance.state,
                phase=EnvironmentLifecyclePhase.FORK,
                duration_ms=_elapsed_ms(branch_started),
                task_id=child.task_id,
                session_id=child.session_id,
                contract_digest=instance.contract_digest,
                backend=instance.backend,
                detail={
                    "branch": branch.to_dict(),
                    "parent_environment_id": lease.instance.instance_id,
                    "parent_snapshot_id": parent_snapshot_id,
                },
            )
            output.append(child)
        self._metrics["fork_ms_total"] = self._metrics.get(
            "fork_ms_total", 0) + _elapsed_ms(started)
        return tuple(output)

    def branches(
        self,
        *,
        parent_environment_id: str = "",
    ) -> tuple[SandboxBranch, ...]:
        return tuple(
            branch
            for branch in self._branches.values()
            if (
                not parent_environment_id
                or branch.parent_environment_id == parent_environment_id
            )
        )

    async def gc_snapshots(
        self,
        *,
        now: Optional[float] = None,
        max_age_seconds: Optional[float] = None,
        keep_latest_per_environment: int = 1,
        dry_run: bool = False,
    ) -> tuple[str, ...]:
        collector = getattr(self.provisioner, "gc_snapshots", None)
        if not callable(collector):
            return ()
        removed = tuple(await collector(
            now=now,
            max_age_seconds=max_age_seconds,
            keep_latest_per_environment=keep_latest_per_environment,
            dry_run=dry_run,
        ))
        if not dry_run:
            self._metrics["snapshots_deleted"] += len(removed)
        return removed

    def _verify_workspace_ownership(
        self,
        ticket: EnvironmentReuseTicket,
    ) -> tuple[bool, str]:
        return self._verify_workspace_scope(
            ticket.workspace_id,
            tenant_id=ticket.tenant_id,
            principal_id=ticket.principal_id,
            project_id=ticket.project_id,
        )

    def _verify_workspace_scope(
        self,
        workspace_id: str,
        *,
        tenant_id: str,
        principal_id: str,
        project_id: str,
    ) -> tuple[bool, str]:
        if self.workspace_store is None:
            return False, "Workspace ownership store 未配置"
        workspace = self.workspace_store.get(workspace_id)
        if workspace is None:
            return False, f"Workspace 不存在: {workspace_id}"
        if str(getattr(workspace.status, "value", workspace.status)) == (
            "archived"
        ):
            return False, "Workspace 已归档"
        for name, actual, expected in (
            ("tenant", workspace.tenant_id, tenant_id),
            ("principal", workspace.owner_principal_id, principal_id),
            ("project", workspace.project_id, project_id),
        ):
            if actual and expected and actual != expected:
                return (
                    False,
                    f"Workspace {name} 不匹配: {actual} != {expected}",
                )
        return True, ""

    def metrics_snapshot(self) -> EnvironmentPoolMetrics:
        return EnvironmentPoolMetrics(**self._metrics)

    def _request_reuse_allowed(
        self,
        contract: EnvironmentContract,
        metadata: Mapping[str, object],
    ) -> bool:
        return self.reuse_policy.allow_reused_for_request(
            risk=_reuse_value(
                metadata,
                contract,
                ("reuse_risk", "risk"),
                EnvironmentReuseRisk.LOW.value,
            ),
            data_sensitivity=_reuse_value(
                metadata,
                contract,
                ("data_sensitivity", "sensitivity"),
                "internal",
            ),
            network_enabled=contract.network.permits_network,
            secret_bearing=bool(contract.secrets),
        )

    def _reuse_decision(
        self,
        lease: EnvironmentLease,
        cleanup_evidence: Mapping[str, object],
        *,
        requested: bool,
    ) -> EnvironmentReuseDecision:
        if not requested:
            return EnvironmentReuseDecision(
                allowed=False,
                risk=EnvironmentReuseRisk.LOW,
                reason="caller requested disposal",
            )
        return self.reuse_policy.evaluate(
            risk=_reuse_value(
                lease.metadata,
                lease.contract,
                ("reuse_risk", "risk"),
                EnvironmentReuseRisk.LOW.value,
            ),
            data_sensitivity=_reuse_value(
                lease.metadata,
                lease.contract,
                ("data_sensitivity", "sensitivity"),
                "internal",
            ),
            network_enabled=lease.contract.network.permits_network,
            secret_bearing=bool(lease.contract.secrets),
            cleanup_evidence=cleanup_evidence,
        )

    async def reap_idle(self, *, now: Optional[float] = None) -> tuple[str, ...]:
        current = time.time() if now is None else float(now)
        disposed: list[str] = []
        for digest, values in tuple(self._idle.items()):
            remaining = []
            for item in values:
                if item.expires_at <= current:
                    if await self._dispose(item.instance):
                        disposed.append(item.instance.instance_id)
                else:
                    remaining.append(item)
            self._idle[digest] = remaining
        return tuple(disposed)

    async def close(self) -> tuple[str, ...]:
        disposed: list[str] = []
        for digest, values in tuple(self._idle.items()):
            for item in values:
                if await self._dispose(item.instance):
                    disposed.append(item.instance.instance_id)
            self._idle[digest] = []
        for key, warm_values in tuple(self._warm.items()):
            for warm_item in warm_values:
                if await self._dispose(warm_item.instance):
                    disposed.append(warm_item.instance.instance_id)
            self._warm[key] = []
        return tuple(disposed)

    def configure_prewarm(
        self,
        template: EnvironmentTemplateManifest,
        spec: PrewarmPoolSpec,
    ) -> None:
        if (
            template.template_id != spec.template_id
            or template.version != spec.version
            or template.digest != spec.digest
            or template.contract.digest != spec.contract_digest
        ):
            raise ValueError("PrewarmPoolSpec 与 Template 不一致")
        self._prewarm_specs[spec.key] = spec
        self._prewarm_templates[spec.key] = template

    async def replenish_prewarm(
        self,
        *,
        queue_depth: int = 0,
        p95_wait_ms: float = 0.0,
        storage_pressure: float = 0.0,
        image_pull_ms: float = 0.0,
    ) -> tuple[str, ...]:
        created: list[str] = []
        for key, spec in tuple(self._prewarm_specs.items()):
            template = self._prewarm_templates.get(key)
            if template is None:
                continue
            current = len(self._warm.get(key, ()))
            attempts = self._metrics["prewarm_created"] + (
                self._metrics["prewarm_failures"])
            failure_rate = (
                self._metrics["prewarm_failures"] / attempts
                if attempts else 0.0
            )
            target = spec.target_ready(
                queue_depth=queue_depth,
                p95_wait_ms=p95_wait_ms,
                warm_hit_rate=self.metrics_snapshot().warm_hit_rate,
                creation_failure_rate=failure_rate,
                storage_pressure=storage_pressure,
                image_pull_ms=image_pull_ms,
            )
            for _index in range(max(0, target - current)):
                try:
                    self._creating += 1
                    try:
                        lease = await self.lifecycle.start(
                            template.contract,
                            task_id="",
                            session_id=f"prewarm:{spec.key}",
                            load_profile=EnvironmentLoadProfile.TOOL_EXECUTION,
                            metadata={
                                "template_id": template.template_id,
                                "template_version": template.version,
                                "template_digest": template.digest,
                                "dependency_lock_digest": (
                                    template.dependency_lock_digest),
                                "prewarmed": True,
                            },
                        )
                    finally:
                        self._creating = max(0, self._creating - 1)
                except Exception:
                    self._metrics["prewarm_failures"] += 1
                    continue
                self._warm.setdefault(key, []).append(_WarmEnvironment(
                    instance=lease.instance,
                    contract=template.contract,
                    expires_at=time.time() + spec.idle_ttl,
                    template_id=template.template_id,
                    template_version=template.version,
                    template_digest=template.digest,
                    contract_digest=template.contract.digest,
                ))
                self._metrics["prewarm_created"] += 1
                created.append(lease.instance.instance_id)
        return tuple(created)

    async def _pop_warm(
        self,
        *,
        template_id: str,
        template_version: str,
        template_digest: str,
    ) -> _WarmEnvironment | None:
        if not template_id:
            return None
        key = next((
            key for key in self._warm
            if (
                key.startswith(
                    f"{template_id}@{template_version}:{template_digest}:")
            )
        ), "")
        values = self._warm.get(key) or []
        current = time.time()
        while values:
            item = values.pop(0)
            if item.expires_at <= current:
                self._metrics["prewarm_expired"] += 1
                await self._dispose(item.instance)
                continue
            return item
        return None

    def capacity_counts(self) -> dict[str, object]:
        warm = sum(len(values) for values in self._warm.values())
        idle = sum(len(values) for values in self._idle.values())
        leased = len(self._leases)
        per_template = {
            key.split(":", 1)[0]: len(values)
            for key, values in self._warm.items()
        }
        for values in self._idle.values():
            for item in values:
                if not item.template_id:
                    continue
                key = f"{item.template_id}@{item.template_version}"
                per_template[key] = per_template.get(key, 0) + 1
        metrics = self.metrics_snapshot()
        return {
            "ready": warm + idle,
            "warm": warm,
            "idle": idle,
            "leased": leased,
            "creating": self._creating,
            "suspended": 0,
            "per_template_ready": per_template,
            "warm_hit_rate": metrics.warm_hit_rate,
            "environment_ready_ratio": metrics.environment_ready_ratio,
            "capacity_saturation_ratio": metrics.capacity_saturation_ratio,
            "prewarm_created": metrics.prewarm_created,
            "prewarm_failures": metrics.prewarm_failures,
        }

    async def dispose_workspace(self, workspace_id: str) -> tuple[str, ...]:
        target = str(workspace_id or "").strip()
        if not target:
            return ()
        disposed: list[str] = []
        for digest, values in tuple(self._idle.items()):
            remaining = []
            for item in values:
                if item.workspace_id == target:
                    if await self._dispose(item.instance):
                        disposed.append(item.instance.instance_id)
                else:
                    remaining.append(item)
            self._idle[digest] = remaining
        return tuple(disposed)

    async def revoke_environment(
        self,
        environment_id: str,
        *,
        reason: str = "",
    ) -> bool:
        target = str(environment_id or "").strip()
        if not target:
            return False
        lease = self._leases.pop(target, None)
        if lease is None:
            self._record_workspace_metric(
                "old_environment_revoke_failed",
                lease=None,
                environment_id=target,
                reason=reason or "environment lease not found",
            )
            return False
        try:
            disposed = await self._dispose(lease.instance)
        except Exception as exc:
            self._record_workspace_metric(
                "old_environment_revoke_failed",
                lease=lease,
                environment_id=target,
                reason=f"{type(exc).__name__}: {exc}",
            )
            raise
        self._record_workspace_metric(
            "old_environment_revoked",
            lease=lease,
            environment_id=target,
            reason=reason,
        )
        return disposed

    async def purge_environment_snapshots(
        self,
        environment_id: str,
    ) -> tuple[str, ...]:
        purge = getattr(
            self.provisioner, "purge_environment_snapshots", None)
        if not callable(purge):
            return ()
        removed = tuple(await purge(environment_id))
        self._metrics["snapshots_deleted"] += len(removed)
        return removed

    async def pause_environment(self, instance_id: str) -> bool:
        pause = getattr(self.provisioner, "pause_environment", None)
        if not callable(pause):
            return False
        return bool(await pause(instance_id))

    async def resume_environment(
        self,
        instance_id: str,
    ) -> EnvironmentInstance:
        resume = getattr(self.provisioner, "resume_environment", None)
        if not callable(resume):
            raise RuntimeError(
                "Environment 后端不支持浅休眠恢复")
        return cast(EnvironmentInstance, await resume(instance_id))

    async def _pop_idle(
        self,
        contract_digest: str,
        *,
        workspace_id: str = "",
        template_id: str = "",
        template_version: str = "",
        template_digest: str = "",
        base_snapshot_id: str = "",
        base_snapshot_digest: str = "",
        external_state_policy_digest: str = "",
        readiness_probe_version: str = "",
    ) -> Optional[_IdleEnvironment]:
        values = self._idle.get(contract_digest) or []
        if not values:
            return None
        current = time.time()
        for index in range(len(values) - 1, -1, -1):
            item = values[index]
            if item.expires_at <= current:
                values.pop(index)
                await self._dispose(item.instance)
                continue
            certificate = item.cleanup_certificate
            if self.require_workspace_ownership and (
                certificate is None
                or certificate.expired
                or not certificate.reusable
            ):
                values.pop(index)
                self._metrics["reuse_rejected_cleanup"] += 1
                await self._dispose(item.instance)
                continue
            if template_id and (
                item.template_id != template_id
                or item.template_version != template_version
                or item.template_digest != template_digest
            ):
                self._metrics["reuse_rejected_template_mismatch"] += 1
                continue
            if (
                self.require_workspace_ownership
                and not template_id
            ):
                self._metrics["reuse_rejected_ownership"] += 1
                continue
            if (
                base_snapshot_id
                and item.base_snapshot_id != base_snapshot_id
            ) or (
                base_snapshot_digest
                and item.base_snapshot_digest != base_snapshot_digest
            ):
                self._metrics["reuse_rejected_snapshot_mismatch"] += 1
                continue
            if (
                external_state_policy_digest
                and item.external_state_policy_digest
                != external_state_policy_digest
            ):
                self._metrics["reuse_rejected_cleanup"] += 1
                continue
            if (
                readiness_probe_version
                and item.readiness_probe_version
                != readiness_probe_version
            ):
                self._metrics["reuse_rejected_cleanup"] += 1
                continue
            if (
                workspace_id
                and item.workspace_id
                and item.workspace_id != workspace_id
            ):
                self._metrics["reuse_rejected_ownership"] += 1
                continue
            if self.require_workspace_ownership and (
                not workspace_id
                or item.workspace_id != workspace_id
            ):
                self._metrics["reuse_rejected_ownership"] += 1
                continue
            values.pop(index)
            return item
        return None

    async def _dispose(self, instance: EnvironmentInstance) -> bool:
        await self.lifecycle.close_environment_resources(
            instance.instance_id,
            task_id=instance.task_id,
            session_id=instance.session_id,
            contract_digest=instance.contract_digest,
            backend=instance.backend,
            state=EnvironmentState(instance.state).value,
        )
        disposed = await self.provisioner.dispose(instance.instance_id)
        if disposed:
            self._metrics["disposed"] += 1
        return disposed

    def _record_workspace_metric(
        self,
        event_type: str,
        *,
        lease: EnvironmentLease | None,
        environment_id: str,
        reason: str,
    ) -> None:
        recorder = getattr(self.workspace_metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            from ...contracts.workspace_control import (
                WorkspaceFencingEvent,
                WorkspaceFencingEventType,
            )

            workspace_id = (
                str(lease.metadata.get("workspace_id") or "")
                if lease is not None else ""
            )
            recorder(WorkspaceFencingEvent(
                event_type=WorkspaceFencingEventType(event_type),
                task_id=lease.task_id if lease is not None else "",
                workspace_id=workspace_id,
                lease_id=lease.lease_id if lease is not None else "",
                environment_id=environment_id,
                metadata={"reason": reason},
            ))
        except Exception:
            pass


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _at(values: Sequence[str], index: int, default: str) -> str:
    if index < len(values):
        value = str(values[index] or "").strip()
        if value:
            return value
    return default


def _string_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(
            text for item in value
            if (text := str(item).strip())
        )
    return ()


def _reuse_value(
    metadata: Mapping[str, object],
    contract: EnvironmentContract,
    names: tuple[str, ...],
    default: str,
) -> str:
    for source in (metadata, contract.metadata):
        for name in names:
            value = str(source.get(name) or "").strip()
            if value:
                return value
    return default


async def _branch_validation_passed(
    lease: EnvironmentLease,
    validator: Optional[Callable[[EnvironmentLease], object]],
) -> bool:
    root = Path(lease.instance.workspace_root)
    if not root.is_dir() or not os.access(
        root, os.R_OK | os.W_OK | os.X_OK
    ):
        return False
    if validator is None:
        return True
    result = validator(lease)
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, Mapping):
        return bool(result.get("passed", result.get("allowed", False)))
    return bool(result)


__all__ = ["EnvironmentPool", "ForkingEnvironmentPort"]
