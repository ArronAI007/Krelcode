"""Environment acquisition, prewarm and idle selection."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import time
from dataclasses import replace
from typing import Callable, Mapping, Optional, Sequence
from krelcode.contracts.environment import EnvironmentInstance, EnvironmentSnapshotRef
from krelcode.contracts.environment_models import EnvironmentContract
from krelcode.contracts.environment_runtime import EnvironmentLease, EnvironmentLoadProfile, EnvironmentLifecyclePhase, ResetMode, SandboxBranch
from krelcode.contracts.environment_reuse import EnvironmentReuseTicket
from krelcode.contracts.environment_reuse_policy import EnvironmentReuseDecision, EnvironmentReuseRisk
from krelcode.contracts.environment_template import EnvironmentTemplateManifest, EnvironmentTemplateStatus


from .pool_support import (
    ForkingEnvironmentPort,
    _IdleEnvironment,
    _WarmEnvironment,
    _at,
    _branch_validation_passed,
    _elapsed_ms,
    _reuse_value,
    _string_tuple,
)


class EnvironmentAcquireMixin:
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
