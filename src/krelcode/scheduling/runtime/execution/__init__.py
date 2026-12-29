"""Canonical runtime execution facade."""

from importlib import import_module as _import_module

_MODULES = (
    "krelcode.execution.tools.runtime.router",
    "krelcode.execution.tools.runtime",
    ".resources",
    ".task_runtime",
    ".task_state_store",
    ".task_phase",
    ".progress_commit",
    ".session_commit",
    ".durable_recovery",
    ".state_tiering",
    ".partitioned_task_store",
    ".task_commit_queue",
    ".fair_scheduler",
    ".task_notifications",
    ".task_reconciler",
    ".wait_gate",
    ".task_rebuild",
    ".schedule_lease_store",
    ".schedule_store",
    ".schedule_scheduler",
    ".workflow_runner",
)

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
    "TaskPhaseHandler",
    "TaskPhaseHandlerNotFound",
    "TaskPhaseHandlerRegistry",
    "TaskPhaseKey",
    "DurableProgressCoalescer",
    "PendingProgress",
    "ProgressSink",
    "SessionCommitError",
    "SessionCommitService",
    "SessionTaskRuntimePort",
    "DurableTaskLocator",
    "DurableTaskTakeoverCoordinator",
    "LocalStateTierManager",
    "LocalPartitionedTaskStateStore",
    "LocalTaskCommitQueue",
    "LocalFairTaskScheduler",
    "LocalTaskNotificationHub",
    "TaskSchedulingReconciler",
    "TaskRebuildAction",
    "TaskSchedulableRebuildResult",
    "TaskSchedulingRebuildPolicy",
    "LocalScheduleLeaseStore",
    "LocalScheduleStore",
    "LocalScheduleScheduler",
    "InMemoryWorkflowNodeExecutionStore",
    "LocalWorkflowNodeExecutionStore",
    "LocalWorkflowRunner",
    "ResultReferenceOutputProjector",
    "TemplateWorkflowSubmissionFactory",
    "WaitStoreWorkflowWaitResolver",
    "SagaCoordinator",
    "SagaStepHandler",
    "build_hitl_metrics",
    "PendingWaitGateAction",
    "PendingWaitGateDecision",
    "evaluate_pending_wait_gate",
    "SandboxRuntime",
]


def __getattr__(name: str) -> object:
    if name not in __all__:
        raise AttributeError(name)
    for relative in _MODULES:
        module = _import_module(relative, __name__)
        try:
            value = getattr(module, name)
        except AttributeError:
            continue
        globals()[name] = value
        return value
    raise AttributeError(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
