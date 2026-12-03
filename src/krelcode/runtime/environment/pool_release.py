"""Environment release, reset and revocation."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import time
from dataclasses import replace
from typing import Mapping, cast
from ...contracts.environment import EnvironmentInstance, EnvironmentSnapshotRef
from ...contracts.environment_runtime import EnvironmentLease, EnvironmentCompletion, EnvironmentLifecyclePhase, ResetMode
from ...contracts.environment_dependency import DependencyDelta
from ...contracts.environment_reuse import EnvironmentCleanupCertificate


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


class EnvironmentReleaseMixin:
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
