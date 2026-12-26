"""Small helpers for the local environment API."""

from __future__ import annotations

from typing import Mapping
from krelcode.contracts.environment_api import EnvironmentApiOperation


def _operation_supported(
    operation: EnvironmentApiOperation,
    lease: object,
    metadata: Mapping[str, object],
) -> bool:
    del metadata
    instance = getattr(lease, "instance", None)
    capabilities = getattr(instance, "capabilities", None)
    if operation in {
        EnvironmentApiOperation.EXECUTE,
        EnvironmentApiOperation.READ_FILE,
        EnvironmentApiOperation.WRITE_FILE,
        EnvironmentApiOperation.LIST_FILES,
        EnvironmentApiOperation.EVENTS,
        EnvironmentApiOperation.CAPACITY,
    }:
        return bool(getattr(capabilities, "supports_code_execution", True))
    if operation is EnvironmentApiOperation.SNAPSHOT:
        return bool(getattr(capabilities, "supports_snapshots", False))
    if operation is EnvironmentApiOperation.FORK:
        return bool(getattr(capabilities, "supports_snapshots", False))
    if operation in {
        EnvironmentApiOperation.PAUSE, EnvironmentApiOperation.RESUME,
    }:
        return bool(getattr(capabilities, "supports_process_pause", False))
    return True
