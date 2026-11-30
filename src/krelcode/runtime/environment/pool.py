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
    EnvironmentPoolMetrics,
    ResetMode,
    SandboxBranch,
)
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


class EnvironmentPool:
    def __init__(
        self,
        provisioner: EnvironmentRuntimePort,
        lifecycle: EnvironmentLifecycleDriver,
        *,
        max_idle_per_contract: int = 2,
        idle_ttl_seconds: float = 300.0,
    ) -> None:
        self.provisioner = provisioner
        self.lifecycle = lifecycle
        self.max_idle_per_contract = max(0, int(max_idle_per_contract))
        self.idle_ttl_seconds = max(1.0, float(idle_ttl_seconds))
        self._idle: dict[str, list[_IdleEnvironment]] = {}
        self._leases: dict[str, EnvironmentLease] = {}
        self._branches: dict[str, SandboxBranch] = {}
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
    ) -> EnvironmentLease:
        started = time.monotonic()
        profile = EnvironmentLoadProfile(load_profile)
        reusable = await self._pop_idle(
            contract.digest,
            workspace_id=workspace_id,
        )
        if reusable is not None:
            reusable = replace(
                reusable,
                task_id=task_id,
                session_id=session_id,
            )
            try:
                if profile is EnvironmentLoadProfile.EVALUATION_TRIAL and (
                    restore_snapshot is None
                ):
                    await self._dispose(reusable)
                    reusable = None
                    lease = await self.lifecycle.start(
                        contract,
                        task_id=task_id,
                        session_id=session_id,
                        load_profile=profile,
                        restore_snapshot=None,
                    )
                    lease = replace(
                        lease,
                        metadata={
                            **dict(lease.metadata),
                            "pool_reuse": False,
                        },
                    )
                    self._metrics["cold_starts"] += 1
                else:
                    lease = EnvironmentLease(
                        lease_id="",
                        task_id=task_id,
                        session_id=session_id,
                        contract=contract,
                        instance=reusable,
                        deployment_mode=profile,
                        metadata={"pool_reuse": True},
                    )
                    if restore_snapshot is not None:
                        lease = replace(
                            lease,
                            instance=await self.reset(
                                lease, snapshot=restore_snapshot),
                        )
                    else:
                        await self.lifecycle.bind_environment(reusable)
                    self._metrics["reuse_hits"] += 1
            except Exception:
                if reusable is not None:
                    await self._dispose(reusable)
                raise
        else:
            lease = await self.lifecycle.start(
                contract,
                task_id=task_id,
                session_id=session_id,
                load_profile=load_profile,
                restore_snapshot=restore_snapshot,
            )
            lease = replace(
                lease,
                metadata={**dict(lease.metadata), "pool_reuse": False},
            )
            self._metrics["cold_starts"] += 1
        self._metrics["acquire_count"] += 1
        self._metrics["acquire_ms_total"] += _elapsed_ms(started)
        self._leases[lease.lease_id] = lease
        return lease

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
    ) -> EnvironmentCompletion:
        started = time.monotonic()
        self._leases.pop(lease.lease_id, None)
        completion = await self.lifecycle.finish(
            lease, success=success, actor=actor)
        if completion.snapshot_ref is not None:
            self._metrics["snapshots_created"] += 1
            self._metrics["snapshot_bytes_created"] += (
                completion.snapshot_ref.size_bytes)
        self._metrics["released"] += 1
        self._metrics["release_ms_total"] += _elapsed_ms(started)
        if completion.disposed:
            return completion
        instance = self.provisioner.inspect(lease.instance.instance_id)
        if keep_for_reuse and self.max_idle_per_contract:
            bucket = self._idle.setdefault(lease.contract.digest, [])
            bucket.append(_IdleEnvironment(
                instance=instance,
                contract=lease.contract,
                expires_at=time.time() + self.idle_ttl_seconds,
                workspace_id=str(lease.metadata.get("workspace_id") or ""),
            ))
            if len(bucket) > self.max_idle_per_contract:
                removed = bucket.pop(0)
                await self._dispose(removed.instance)
        else:
            await self._dispose(instance)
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
            replacement = await self.lifecycle.start(
                lease.contract,
                task_id=lease.task_id,
                session_id=lease.session_id,
                deployment_mode=lease.deployment_strategy,
                load_profile=lease.deployment_mode,
            )
            instance = replacement.instance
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
        await self.lifecycle.bind_environment(instance)
        self._leases[lease.lease_id] = EnvironmentLease(
            lease_id=lease.lease_id,
            task_id=lease.task_id,
            session_id=lease.session_id,
            contract=lease.contract,
            instance=instance,
            deployment_mode=lease.deployment_mode,
            deployment_strategy=lease.deployment_strategy,
            acquired_at=lease.acquired_at,
            expires_at=lease.expires_at,
            metadata=lease.metadata,
        )
        self._metrics["resets"] += 1
        self._metrics["reset_ms_total"] += _elapsed_ms(started)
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
        return tuple(disposed)

    async def _pop_idle(
        self,
        contract_digest: str,
        *,
        workspace_id: str = "",
    ) -> Optional[EnvironmentInstance]:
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
            if workspace_id and item.workspace_id != workspace_id:
                continue
            values.pop(index)
            return item.instance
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


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _at(values: Sequence[str], index: int, default: str) -> str:
    if index < len(values):
        value = str(values[index] or "").strip()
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
