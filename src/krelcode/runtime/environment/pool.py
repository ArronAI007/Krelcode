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
from krelcode.contracts.workspace_ports import ProjectWorkspaceStorePort
from .lifecycle import EnvironmentLifecycleDriver


from .pool_release import EnvironmentReleaseMixin


from .pool_acquire import EnvironmentAcquireMixin








class EnvironmentPool(
    EnvironmentAcquireMixin,
EnvironmentReleaseMixin):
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


    def metrics_snapshot(self) -> EnvironmentPoolMetrics:
        return EnvironmentPoolMetrics(**self._metrics)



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











# re-exported from .pool_support (public surface preserved)
from .pool_support import (
    ForkingEnvironmentPort as ForkingEnvironmentPort,
    _IdleEnvironment as _IdleEnvironment,
    _WarmEnvironment as _WarmEnvironment,
    _at as _at,
    _branch_validation_passed as _branch_validation_passed,
    _elapsed_ms as _elapsed_ms,
    _reuse_value as _reuse_value,
    _string_tuple as _string_tuple,
)



__all__ = ["EnvironmentPool", "ForkingEnvironmentPort"]
