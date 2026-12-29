"""Small helpers for the local environment API."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Mapping
from krelcode.contracts.environment_api import (
    EnvironmentApiError,
    EnvironmentApiException,
    EnvironmentApiOperation,
    EnvironmentErrorCode,
    EnvironmentExecRequest,
    EnvironmentExecResult,
)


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


async def execute_container_if_needed(
    api: object,
    environment_id: str,
    lease: object,
    request: EnvironmentExecRequest,
    workspace: str | Path,
    cwd: str | Path,
) -> EnvironmentExecResult | None:
    """Execute through the task's persistent container session when present."""
    from krelcode.contracts.environment import ContainerSessionRef
    from krelcode.execution.safety.sandbox_runtime import ContainerSessionError

    metadata = getattr(lease, "metadata", {})
    raw = metadata.get("container_session") if isinstance(
        metadata, Mapping) else None
    pool = getattr(api, "pool", None)
    lifecycle = getattr(pool, "lifecycle", None)
    manager = getattr(lifecycle, "container_sessions", None)
    if not isinstance(raw, Mapping) or manager is None:
        return None
    ref = ContainerSessionRef.from_mapping(raw)
    workspace_path = Path(workspace)
    relative = Path(cwd).resolve().relative_to(workspace_path.resolve())
    mount = ref.workspace_mount or "/workspace"
    container_cwd = (
        mount if str(relative) == "." else f"{mount}/{relative.as_posix()}")
    started = time.monotonic()
    try:
        output = await asyncio.to_thread(
            manager.exec,
            ref,
            ["/bin/sh", "-lc", request.command],
            cwd=container_cwd,
            timeout=request.timeout_seconds,
            env=dict(request.env),
        )
    except ContainerSessionError as exc:
        raise EnvironmentApiException(EnvironmentApiError(
            code=EnvironmentErrorCode.EXEC_FAILED,
            message=str(exc),
            environment_id=environment_id,
            operation="execute",
            retryable=True,
        )) from exc
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    result = EnvironmentExecResult(
        exit_code=output.exit_code,
        stdout=output.stdout,
        stderr=output.stderr,
        duration_ms=duration_ms,
        metadata={
            "runtime": "container",
            "container_name": ref.container_name,
            "container_cwd": container_cwd,
        },
    )
    record = getattr(api, "_record_event", None)
    updated = (
        record(environment_id, "environment.executed", {
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "runtime": "container",
        })
        if callable(record) else None
    )
    if updated is not None:
        from dataclasses import replace
        return replace(result, event_cursor=updated.event_cursor)
    return result
