"""Environment pool with leases, reset/fork and idle reaping."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Optional, Protocol, cast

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
        snapshot: object | None = None,
    ) -> EnvironmentInstance:
        started = time.monotonic()
        resetter = getattr(self.provisioner, "reset", None)
        if not callable(resetter):
            raise RuntimeError("当前 Environment 后端不支持 Reset")
        instance = cast(
            EnvironmentInstance,
            await resetter(lease.instance.instance_id, snapshot),
        )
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
    ) -> tuple[EnvironmentLease, ...]:
        forker = getattr(self.provisioner, "fork", None)
        if not callable(forker):
            raise RuntimeError("当前 Environment 后端不支持 Fork")
        instances = await forker(lease.instance.instance_id, count=count)
        self._metrics["forks"] += len(instances)
        output: list[EnvironmentLease] = []
        for instance in instances:
            try:
                await self.lifecycle.bind_environment(instance)
            except Exception:
                await self._dispose(instance)
                raise
            child = EnvironmentLease(
                lease_id="",
                task_id=lease.task_id,
                session_id=lease.session_id,
                contract=lease.contract,
                instance=instance,
                deployment_mode=lease.deployment_mode,
                deployment_strategy=lease.deployment_strategy,
            )
            self._leases[child.lease_id] = child
            output.append(child)
        return tuple(output)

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


__all__ = ["EnvironmentPool", "ForkingEnvironmentPort"]
