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
from .durable_recovery import (
    DurableTaskLocator,
    DurableTaskTakeoverCoordinator,
)
from .state_tiering import LocalStateTierManager
from .partitioned_task_store import LocalPartitionedTaskStateStore
from .task_commit_queue import LocalTaskCommitQueue
from .fair_scheduler import LocalFairTaskScheduler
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
    "DurableTaskLocator",
    "DurableTaskTakeoverCoordinator",
    "LocalStateTierManager",
    "LocalPartitionedTaskStateStore",
    "LocalTaskCommitQueue",
    "LocalFairTaskScheduler",
    "SandboxRuntime",
]
