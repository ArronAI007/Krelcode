"""Canonical runtime execution facade."""

from krelcode.tools.runtime import (
    LocalToolRuntime,
    MCPRuntime,
    RemoteRuntime,
    SandboxRuntime,
)
from krelcode.tools.runtime.router import ExecutionRuntimeRouter
from .resources import LocalRuntimeResourceRegistry, RuntimeResourceAdapter
from .task_runtime import LocalRuntimeTaskHandle, LocalTaskRuntime
from .task_state_store import RuntimeStateStoreCorrupted
from .task_errors import RuntimeCapacityExceeded

__all__ = [
    "ExecutionRuntimeRouter",
    "LocalRuntimeTaskHandle",
    "LocalRuntimeResourceRegistry",
    "LocalTaskRuntime",
    "LocalToolRuntime",
    "MCPRuntime",
    "RemoteRuntime",
    "RuntimeResourceAdapter",
    "RuntimeCapacityExceeded",
    "RuntimeStateStoreCorrupted",
    "SandboxRuntime",
]
