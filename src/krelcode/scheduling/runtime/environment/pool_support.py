"""Shared environment-pool value types and helpers."""

from __future__ import annotations

import inspect
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol, Sequence
from krelcode.contracts.environment import EnvironmentInstance
from krelcode.contracts.environment_models import EnvironmentContract
from krelcode.contracts.environment_runtime import EnvironmentLease
from krelcode.contracts.environment_reuse import EnvironmentCleanupCertificate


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
