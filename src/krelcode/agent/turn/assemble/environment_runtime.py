"""Runtime-facing Environment lifecycle methods."""

from __future__ import annotations

from ....contracts.environment import (
    EnvironmentContract,
    EnvironmentCreateRequest,
    EnvironmentInstance,
    EnvironmentRuntimePort,
    EnvironmentSnapshotRef,
)


class EnvironmentRuntimeMixin:
    environment_runtime: EnvironmentRuntimePort | None

    async def provision_environment(
        self,
        contract: EnvironmentContract,
        *,
        task_id: str = "",
        session_id: str = "",
    ) -> EnvironmentInstance:
        if self.environment_runtime is None:
            raise RuntimeError("Runtime 未配置 EnvironmentRuntimePort")
        instance = await self.environment_runtime.create(
            EnvironmentCreateRequest(
                contract=contract,
                task_id=task_id,
                session_id=session_id,
            ))
        return await self.environment_runtime.prepare(instance.instance_id)

    async def snapshot_environment(
        self,
        instance_id: str,
    ) -> EnvironmentSnapshotRef:
        if self.environment_runtime is None:
            raise RuntimeError("Runtime 未配置 EnvironmentRuntimePort")
        return await self.environment_runtime.snapshot(instance_id)

    async def restore_environment(
        self,
        instance_id: str,
        snapshot: EnvironmentSnapshotRef,
    ) -> EnvironmentInstance:
        if self.environment_runtime is None:
            raise RuntimeError("Runtime 未配置 EnvironmentRuntimePort")
        return await self.environment_runtime.restore(instance_id, snapshot)

    async def dispose_environment(self, instance_id: str) -> bool:
        if self.environment_runtime is None:
            return False
        return await self.environment_runtime.dispose(instance_id)


__all__ = ["EnvironmentRuntimeMixin"]
